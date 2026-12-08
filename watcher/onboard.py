"""Onboarding: turn (URL + plain-English intent) into a deterministic spec.

One LLM call per onboarding (plus one feedback retry). The model sees a
compact page digest — title, JSON-LD blocks, visible text — and must answer
with a spec JSON plus its own prediction of whether the trigger is met on the
CURRENT page. We then evaluate the spec locally; if our verdict disagrees with
the model's prediction the spec gets one correction round, and a second
disagreement lands the watch in needs_review instead of silently watching the
wrong thing.
"""
from __future__ import annotations

import json
import logging
import re

from . import evaluate, llm, net, notify

log = logging.getLogger("watcher.onboard")

# Transient failures (fetch error/challenge/block, outage page, JS skeleton
# while the browser is in cooldown, LLM endpoint unreachable) retry on this
# schedule before the watch goes to a human: ~7.75 h of patience in total.
# Waiting IS the retry for a challenge — the same doctrine as check_once.
RETRY_BACKOFF_MINUTES = (15, 30, 60, 120, 240)

LDJSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.S | re.I)


def page_digest(html: str, max_chars: int) -> str:
    """Title + JSON-LD + visible text, budgeted. JSON-LD matters most for
    commerce pages (schema.org Offer.availability), so it gets its own slice."""
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    title = " ".join(m.group(1).split()) if m else ""
    ld = "\n".join(b.strip() for b in LDJSON_RE.findall(html or ""))[: max_chars // 3]
    text = evaluate.html_to_text(html)[: max_chars]
    return f"title: {title}\n\njson-ld:\n{ld}\n\nvisible text:\n{text}"


def _prompt(url: str, intent: str, digest: str, feedback: str | None) -> list[dict]:
    system = (
        "You design website change-detection specs. Given a page snapshot and "
        "what the user wants to be told about, reply with exactly ONE JSON "
        "object and nothing else:\n"
        '{"mode":"condition"|"hash",\n'
        ' "present":["string",...],   // texts whose APPEARANCE means the user\'s condition is met\n'
        ' "absent":["string",...],    // texts whose PRESENCE means it is NOT met (e.g. "out of stock")\n'
        ' "min_present":1,\n'
        ' "name":"short human label for this watch, <= 60 chars, e.g. \'Reflx Lab Double X — back in stock\'",\n'
        ' "current_met": true|false, // your judgement: is the condition met on THIS page right now?\n'
        ' "notes":"one short sentence for the user"}\n'
        "Rules: use mode 'hash' only if the user wants any change on the page "
        "(then present/absent are ignored and current_met is false). "
        "Needles must be short literal strings that appear (or would appear) on "
        "the page — prefer stable machine signals from json-ld (e.g. "
        "schema.org/InStock, schema.org/OutOfStock) over marketing prose. "
        "present must have at least one needle. absent needles must not match "
        "when the condition IS met, and when it is NOT met at least one of them "
        "must be on the page right now. Never pick strings that only occur "
        "inside <script> code. "
        "The name should identify the thing being watched (product/page title) "
        "plus the intent — not the raw URL."
    )
    user = f"URL: {url}\nUser intent: {intent}\n\nPage snapshot:\n{digest}"
    if feedback:
        user += ("\n\nYour previous spec was wrong: our deterministic check "
                 f"disagreed with your current_met prediction ({feedback}). "
                 "Fix the needles and reply with a corrected JSON object.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def build_spec(cfg: dict, url: str, intent: str, html: str) -> tuple[dict | None, str | None, str | None]:
    """Returns (spec, suggested_name, error). Raises nothing; LLM failures come
    back as error. The name is a SUGGESTION — the caller decides whether to
    keep it (it only sticks on watches the user never named)."""
    spec, name, err, _transient = build_spec_ex(cfg, url, intent, html)
    return spec, name, err


def build_spec_ex(cfg: dict, url: str, intent: str, html: str):
    """build_spec plus a `transient` flag: True when every attempt died on
    the LLM endpoint itself (unreachable, HTTP error, garbage) — worth trying
    again later. A spec that failed validation/cross-check, or a thinking
    model that ran out of budget, is deterministic: not transient."""
    max_chars = cfg["llm"].get("max_html_chars", 24000)
    digest = page_digest(html, max_chars)
    feedback = None
    transient = True
    for _attempt in range(2):                # initial attempt + one correction round
        try:
            raw = llm.chat_json(cfg, _prompt(url, intent, digest, feedback))
        except llm.LLMError as e:
            if isinstance(e, llm.LLMBudgetError):
                transient = False
            # a flaky endpoint reply (empty content, garbage JSON, timeout) is
            # retryable: the feedback line changes the prompt, so attempt 2 is
            # not the same deterministic call. Only a second failure aborts.
            feedback = f"your previous reply was unusable ({e}); " \
                "reply with only the JSON object"
            continue
        transient = False                    # the model answered: the rest is deterministic
        current_met = raw.pop("current_met", None)
        suggested = raw.pop("name", None)
        if not isinstance(suggested, str) or not suggested.strip():
            suggested = None
        else:
            suggested = " ".join(suggested.split())[:60]
        err = evaluate.validate_spec(raw)
        if err:
            feedback = f"invalid spec: {err}"
            continue
        spec = evaluate.normalize_spec(raw)
        if spec["mode"] == "hash":
            # nothing to cross-check: a hash watch has no baseline yet, so it
            # can never be "met" locally; demanding a matching prediction only
            # failed models that (reasonably) answered true
            return spec, suggested, None, False
        ev = evaluate.evaluate(spec, html, None)
        verdict = ev["status"] == "changed"
        if not isinstance(current_met, bool):
            feedback = "missing or non-boolean current_met"
            continue
        code_only = evaluate.code_only_hits(spec, html)
        if code_only:
            feedback = (f"needle(s) {code_only} appear only inside the page's "
                        "JavaScript/CSS (e.g. theme translation strings that are "
                        "there whatever the state) — use visible text or json-ld")
            continue
        if (verdict == current_met and not verdict and spec["absent"] and not ev["matched"]["absent_hits"]):
            # agreement on "not met" proves nothing if none of the not-yet
            # signals is on the page: the detector would be blind on day one
            feedback = ("you say the condition is NOT met, but none of your absent "
                        "needles appears on the page right now — pick absent "
                        "needles that are visibly present on THIS page")
            continue
        if verdict == current_met:
            return spec, suggested, None, False
        feedback = (f"local evaluation says condition is "
                    f"{'MET' if verdict else 'NOT met'} on this page, "
                    f"you predicted current_met={current_met}")
    return None, None, f"spec failed cross-check after 2 attempts: {feedback}", transient


def _fail_refit(cfg: dict, conn, watch: dict, reason: str) -> dict:
    """Auto re-fit failure: the OLD spec survives (a blind detector beats no
    detector — the page may come back), the watch pauses for review, and the
    user always gets the bad news by email."""
    from . import db as dbmod
    # this email IS the alert: mark it in the same write as the status
    updated = dbmod.set_spec(conn, watch["id"], watch["spec_json"],
                             "needs_review", reason, health="needs_review")
    try:
        notify.notify_refit(cfg, watch, False,
                            reason + " — the old detector was kept and the watch "
                            "is paused for review")
    except notify.NotifyError as e:
        log.warning("refit failure email failed for watch %s: %s", watch["id"], e)
    return updated


def _retry_or_fail(cfg: dict, conn, watch: dict, check_status: str,
                   check_detail: str, reason: str, rung: int | None = None,
                   shell: int | None = None) -> dict:
    """A transient failure: record the check row, then either schedule the
    next attempt (status unchanged, old spec kept) or — once the backoff
    schedule is exhausted — hand the watch to a human like before."""
    from . import db as dbmod
    attempts = watch.get("onboard_attempts") or 0
    if attempts < len(RETRY_BACKOFF_MINUTES):
        delay = RETRY_BACKOFF_MINUTES[attempts]
        dbmod.record_check(conn, watch["id"], check_status, rung=rung, shell=shell,
                           detail=f"{check_detail}; retrying in {delay} min "
                                  f"(attempt {attempts + 1}/"
                                  f"{len(RETRY_BACKOFF_MINUTES) + 1})")
        dbmod.note_onboard_retry(conn, watch["id"], delay)
        return dbmod.get_watch(conn, watch["id"])
    dbmod.record_check(conn, watch["id"], check_status, rung=rung, shell=shell,
                       detail=check_detail)
    reason = f"{reason} (gave up after {attempts + 1} attempts)"
    if watch["status"] == "refitting":
        return _fail_refit(cfg, conn, watch, reason)
    return dbmod.set_spec(conn, watch["id"], None, "needs_review", reason)


def onboard(cfg: dict, conn, watch: dict) -> dict:
    """Fetch + build spec + persist. Never raises; outcome is on the watch row.

    Two entry modes: 'pending' (first onboarding — silent outcomes, the user
    is watching the UI) and 'refitting' (auto re-fit after the detector went
    blind — the OLD spec survives every failure path, and the user ALWAYS
    gets an email with the outcome, including a re-fit that hits a page
    outage or a new bot wall)."""
    refit = watch["status"] == "refitting"
    with net.allow_rescue():           # the one place rung 4 (LLM rescue) may run
        result = net.fetch(watch["url"])
    from . import db as dbmod
    if not result.ok:
        reason = result.error or f"fetch {result.status} (HTTP {result.code})"
        return _retry_or_fail(
            cfg, conn, watch, result.status, f"onboard fetch failed: {reason}",
            (f"could not re-fetch the page while re-fitting: {reason}" if refit
             else f"could not fetch page: {reason}"), rung=result.rung)
    if refit and net.looks_unreal(result.code, result.text):
        # a 200-shaped outage or a NEW bot wall: fitting a detector to an
        # interstitial would produce a confidently wrong watcher
        return _retry_or_fail(
            cfg, conn, watch, "unreal", "re-fit fetch looks like an outage/bot-wall",
            "the page appears to be DOWN or behind a NEW bot check (HTTP 200 "
            "interstitial) — refusing to fit a detector to it; the watch is "
            "paused for review", rung=result.rung)
    if result.shell:
        # the browser rung was disabled/missing/in cooldown, so all we have is
        # the empty JavaScript skeleton: a detector fitted to it watches nothing
        return _retry_or_fail(
            cfg, conn, watch, "unreal", "onboard fetch got only a JavaScript skeleton",
            "the page is rendered by JavaScript and the rendering browser is "
            "unavailable (disabled, not installed, or in cooldown) — refusing to "
            "fit a detector to an empty skeleton", rung=result.rung, shell=1)
    spec, suggested_name, err, transient = build_spec_ex(
        cfg, watch["url"], watch["intent"], result.text)
    if err and transient:
        return _retry_or_fail(cfg, conn, watch, "error", f"LLM unavailable: {err}",
                              (f"the LLM could not fit a new detector: {err}"
                               if refit else err), rung=result.rung)
    if err:
        if refit:
            return _fail_refit(cfg, conn, watch,
                               f"the LLM could not fit a new detector: {err}")
        return dbmod.set_spec(conn, watch["id"], None, "needs_review", err)
    # The LLM name only sticks while the watch is unnamed, or already carries
    # an auto-name (a re-fit may improve it). A user-typed name is never touched.
    if suggested_name and (watch["name"] is None or watch["name"] == watch["url"]
                           or watch.get("name_is_auto")):
        dbmod.update_watch(conn, watch["id"],
                           {"name": suggested_name, "name_is_auto": 1})
    dbmod.record_check(conn, watch["id"], "ok", rung=result.rung,
                       detail="detector re-fitted; watching" if refit
                       else "detector fitted; watching")
    # a new detector starts a new baseline (url edits, re-fits, a condition ->
    # hash switch): never diff the page against an old spec's fingerprint
    updated = dbmod.set_spec(conn, watch["id"], json.dumps(spec), "ready", None,
                             clear_baseline=True)
    if refit:
        needles = (f"present={spec['present']} absent={spec['absent']}"
                   if spec["mode"] == "condition" else "mode=hash")
        try:
            notify.notify_refit(
                cfg, watch, True,
                f"new detector fitted: {needles}"
                + (f"; notes: {spec['notes']}" if spec["notes"] else "")
                + ". The watch is watching again.")
        except notify.NotifyError as e:
            log.warning("refit success email failed for watch %s: %s", watch["id"], e)
    return updated
