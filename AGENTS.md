# AGENTS.md — working on Watcher

## Project mode: REAL

GitHub `nkavassalis/watcher`, **public** (Nick asked to open-source it),
default branch `main`. Verify `gh auth status` shows `nkavassalis` before any
push. Both test tiers + ruff + the secret scan green before any push.
No auth in the app — LAN/perimeter hosting only (Nick's explicit call, see
Design decisions); the README says so loudly.

## Purpose

Single-user self-hosted "watch a website for the change I care about" tool:
you give it a URL plus a plain-English intent ("back in stock"), it uses an
LLM **once** to fit a small deterministic detection spec to the page, then
polls on a schedule (default daily) with zero LLM calls and emails you via
Gmail when the condition flips. Spirit: *the model designs the detector, the
code runs it* — everything on the hot path is deterministic, inspectable
JSON, and testable without any model.

## Layout

```
run.py                  thin wrapper; the real entrypoint is watcher/cli.py
watcher/cli.py          argparse entry; daemon launch is `python -m watcher`
watcher/config.py       DEFAULTS <- config.json <- env, deep-merged; masked_config()
watcher/db.py           ALL SQL: watches, checks, per-host backoff table;
                        additive _migrate() only (name column backfill 2026-11-15)
watcher/net.py          the one outbound path: cookie jar (rung 0), delayed
                        browser-header retry (rung 1), ladder orchestration
watcher/browser.py      rungs 2-4: persistent-context Chromium, consent rules,
                        gated LLM rescue (hard action allowlist)
watcher/llm.py          OpenAI-compatible chat client (urllib only); JSON extraction
watcher/evaluate.py     spec validation + deterministic evaluation (imports NO llm)
watcher/onboard.py      URL+intent -> spec, with the current_met cross-check
watcher/notify.py       Gmail send, sparky-style (stored OAuth, no SDK)
watcher/scheduler.py    in-process threads: Scheduler (due checks, then <=1
                        onboarding per tick; check_once()) + HealthMonitor
                        (health_pass + scheduler-heartbeat stall alarm)
watcher/web.py          Flask factory, thin routes, input hygiene, JSON-only errors
watcher/templates/      one template; watcher/static/ one JS + one CSS
tests/                  hermetic tier + `-m ui` Playwright tier
scripts/gate.sh         the pre-push gate (also run by .githooks/pre-push)
scripts/secret-scan.sh  run before every commit/push
scripts/setup.sh        idempotent env setup (venv, deps, hooks, chromium, config seed)
config.example.json     placeholder config seeded by setup.sh on fresh clones
config.json             LOCAL ONLY (gitignored): real LLM endpoint etc.
```

## How to run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt \
    && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env              # or write config.json (see README table)
.venv/bin/python -m watcher --host 127.0.0.1 --port 8177
```

Open http://127.0.0.1:8177 — empty list, add form at the bottom, settings
gear top-right. For the long-lived house instance, launch supervised (no
systemd on this box): a `nohup bash -c 'while true; do .venv/bin/python -m
watcher --host <LAN-IP> --port 8177 >> logs/watcher.log 2>&1; sleep 5; done'`
loop — the live parent loop is the proven-surviving topology on this
container; `python -m watcher` (never `python run.py`) so other projects'
`pkill -f run.py` can't hit it. Verified live 2026-11-15: listens on the LAN
bind, `/api/health` ok, graination watch onboarded + polled.

## How to run the tests

```bash
.venv/bin/python -m pytest              # hermetic tier: 186 pass, 1 skip (theme)
.venv/bin/python -m pytest -m ui        # browser tier: 8 pass; needs port 8177 free
.venv/bin/ruff check .                  # clean
```

Current state (2026-12-08, after the 9-PR review fix stack): 186 hermetic +
8 browser tests, all passing on
Python 3.12.3 / Flask 3.1 / Playwright 1.63 (pinned). The ui tier boots the
real app subprocess plus a **local stub shop and local stub OpenAI endpoint**
— no third party is contacted by either tier.

## Design decisions (and why — don't undo casually)

- **No auth at all** (Nick's call 2026-11). Perimeter/LAN owns access; the
  README carries the loud warning. Do not "add a login" without asking.
- **LLM only at onboarding; zero calls on the poll path.** Token discipline
  (house invariant 11). `test_periodic_check_makes_zero_llm_calls` patches
  every llm entrypoint to raise — keep that test.
- **The cross-check** (2026-11): the onboarding model must predict
  `current_met` for the page as it is NOW; we evaluate the spec ourselves and
  a disagreement gets one feedback round, then `needs_review`. Without it a
  confidently wrong spec silently watches nothing. This caught real design
  risk in testing; do not remove it to "reduce latency". Agreement alone is
  not enough (review 2026-12-08 — agreeing on "not met" proved nothing when
  no needle matched): a spec predicted NOT met must have ≥1 absent needle on
  the page now (else it is blind on day one), and no hit needle may occur
  only inside non-JSON-LD `<script>`/`<style>` (`evaluate.code_only_hits` —
  theme translation tables carry "Sold out" on every page). Both are
  feedback rounds, not new LLM calls. Condition specs need ≥1 `present`
  needle: a disappearance-only spec fires on any outage/redesign page.
- **Specs are literal strings only** — `present`/`absent` needles + `mode:
  hash`. No regex, no CSS selectors, no model-supplied code. The haystack is
  raw HTML + normalized visible text, so JSON-LD signals
  (`schema.org/OutOfStock`) are matchable — that's what the graination
  onboarding picked on the live run (2026-11-15, verified).
- **Edge-triggered email** (condition specs): one email per transition into
  `changed`, not per poll; hash specs email on every change. Otherwise a
  restocked page emails daily forever. The edge is measured against
  `db.last_verdict()` — the last check that actually *evaluated* the page
  (`ok`/`changed`) — never `watches.last_status`, which errors, challenges,
  outages and suspect rows also overwrite (scar 2026-12-08 review: in stock →
  one timeout → in stock re-sent the alert). Onboarding's "detector fitted"
  `ok` row re-arms it on purpose.
- **Challenge ≠ block**: a bot challenge is a machine problem — waiting IS
  the retry, so challenged keeps the user interval and counts as ONE attempt
  (rung-1 retry returns as-is). 403/429 without a challenge signature is a
  block and pauses the whole HOST with doubling backoff (hosts table).
- **check_once() is the single pending-vs-error decision point** (house
  invariant 12). Never fork that logic; scheduler crash-handling mirrors it.
- **`notify_email` absent = default 1; present-but-invalid = 400** — a typo'd
  boolean must not silently disable someone's email.
- **Gmail send is dep-free** (sparky's shape): refresh from
  `client_secret.json`/`tokens.json` in `gmail_dir`, cache the access token
  back to disk, POST base64url MIME. Missing mailbox ⇒ NotifyError ⇒ the
  check still records `changed` + `EMAIL FAILED` in the detail. A broken
  mailbox must never kill a poll.
- **Browser rungs are optional at runtime**: `browser.py` imports playwright
  at module top so `net.fetch` can catch ImportError and stop at rung 1.
  Per-host launch cooldown (default 600 s) so a stuck site can't fork a
  browser per second.
- **Settings UI cannot edit `llm.api_key` or `gmail_dir`** — file/env only;
  `masked_config()` masks the key. Keep new secrets out of the UI too.

- **Name policy**: the onboarding call also returns a short human `name`
  (<= 60 chars), stored only as an *auto*-name (`name_is_auto=1`) on unnamed
  watches. A user-typed name is never overwritten — not even by re-fits;
  re-fits refresh auto-names. Clearing the name in the edit sheet hands it
  back to the guesser. Live-verified 2026-11-15: the house vLLM named the
  graination watch "Reflx Lab Double-X 5222 — back in stock" (auto:1) on a
  throwaway instance, and left Nick's hand-typed "Kodak Double X" alone on
  the live one (auto:0).
- **A flaky LLM reply is retryable, not fatal** (scar 2026-11-15: vLLM once
  returned empty content and the watch went needs_review on one hiccup):
  `build_spec` turns an `LLMError` into feedback for attempt 2, and
  `llm.chat` falls back to `reasoning_content`/`reasoning` when `content` is
  empty. **But empty replies from a thinking model are usually NOT flakes**
  (scar 2026-12-08: michikake "failed cross-check" twice — `finish_reason:
  length`, 1200/1200 tokens all reasoning, zero answer; deterministic, the
  retry could never save it): `llm.max_tokens` (default 4000; the live box
  runs 8000) sizes the budget, and budget-exhausted-without-answer raises a
  named `LLMError` instead of the generic empty-reply one.
- **Self-healing detectors (two-strike staleness → auto re-fit).** A condition
  spec carrying `absent` needles that finds NEITHER present nor absent on the
  page is *blind* — the site redesigned around it. One blind poll of a real
  page writes a `suspect` check row (no drama); the SECOND consecutive one
  marks `stale`, keeps the old spec, and sets status `refitting`, which the
  onboarding pass picks up like a pending watch. Outage/bot-wall 200s
  (`net.looks_unreal`: <300 chars of non-whitespace content, or an
  outage/interstitial signature in the head) record `unreal` and NEVER count —
  and two strikes means two *observations*: the second only counts once the
  first sighting of the trailing suspect run is ≥ min(interval, 60 min) old
  (`db.suspect_streak_start`; a double-click on check-now used to fire a
  re-fit). `check_once` is serialized per watch (in-process lock) and works on
  a fresh row read under the lock, so check-now racing the scheduler can't
  double-email or double-strike —
  a page outage must not burn the detector or fire an LLM call. Only `ready`
  watches can be checked at all: the check-now API 409s anything else, and
  the row renders the ⟳ button only when `status === 'ready'` (no button
  that can only fail). The re-fit
  itself refuses to fit a spec to an unreal page ("NEW bot check or outage"
  alert instead), keeps the OLD spec on every failure path, and — Nick's rule
  — **always emails the outcome** (success and failure), independent of the
  per-watch `notify_email` toggle (operational alert ≠ change notification).
  Cooldown: blind again within `REFIT_COOLDOWN_HOURS` (24) of the last
  auto-refit → `needs_review` + email, no second LLM burn. Appearance-only
  specs (`absent: []`) are never blind — zero hits is their normal waiting
  state; this is a documented detection limit, not an oversight.
- **A 200 is only success if it has a page** (scar 2026-12-08: a hash watch
  on Canada Post tracking compared the same 120-char JS skeleton hourly for
  15 days while the parcel was delivered — the ladder stopped at rung 0
  because the status code was fine). `net.looks_shell`: raw HTML ≥ 1000
  chars but < 300 chars of visible text = a client-side-rendered shell →
  `fetch_http` reports `needs_browser`, the ladder climbs to the browser
  rungs, and the caller falls back to the shell result (honest rung in the
  checks table) when the browser is disabled/unavailable/cooldown **or
  errors**. A skeleton is never judged as the page: a blind verdict on a
  shell records `unreal` (never a staleness strike — it used to drive an LLM
  re-fit fitted to the skeleton), onboarding and re-fits refuse to fit to
  one, and every evaluated row records `shell=` so `shell_only` fires for
  condition watches too. A browser-rendered page is re-checked with
  `looks_shell`. Distinct
  from `looks_unreal` (tiny HTML or outage/bot-wall signatures), which is
  about not counting garbage against a detector.
- **Watch health watchdog (the watchdog's mouth).** Every state in which a
  watch *cannot possibly fire* emails exactly once per episode —
  `health_pass()` runs on its OWN thread (`HealthMonitor`, every
  `scheduler.health_seconds`, own connection), NOT inside the scheduler tick
  (review 2026-12-08: a hung tick silenced the alarms meant to report it). The
  monitor also watches the scheduler heartbeat and emails once if a tick runs
  longer than `scheduler.stall_minutes` (45) or the thread dies. Marker writes
  are compare-and-set (`mark_health(expect=)`) and the "already emailed"
  marker is written in the same statement as the status (`set_spec(health=)`)
  because two threads now touch it. It is deterministic/LLM-free, and
  edge-triggers via `watches.health_alert_kind` (re-arms when the watch
  recovers; re-fires on the next episode). Ailments: `needs_review` (any
  path that lands it there — onboarding failure included; scar 2026-12-08:
  a watch sat in needs_review for 10 days with no email because only the
  `changed` transition had a mouth), `not_checked` (last check older than
  2× interval + 2h grace and the host isn't blocked), `blind_streak` (5
  consecutive challenged/blocked/error/unreal checks), `shell_only` (fetches
  keep resolving to a JS skeleton while the browser rung is unavailable —
  `record_check(shell=…)` records it). Health emails are operational: they
  ignore the per-watch `notify_email` toggle, like re-fit alerts. Refit/
  cooldown/crash paths `mark_health` themselves so the same episode never
  double-mails. Paused watches are silent (user's choice); the appearance-
  only condition spec remains the one documented undetectable state.
- **Settings Save never launders an env-provided `api_key` onto disk**
  (`config.save` blanks it; a file-origin key round-trips).

## Invariants (test-enforced unless noted)

1. All SQL in `db.py`; routes thin, no SQL in `web.py`. (convention, review)
2. `/api/*` errors are JSON, never HTML 500. `test_errors_under_api_are_json`
3. `record_check()` is THE one place a check outcome is written. (review)
4. Poll path makes zero LLM calls. `test_periodic_check_makes_zero_llm_calls`,
   `test_rescue_is_onboarding_only` — the rung-4 rescue is the one LLM call
   reachable from `net.fetch`, so it is opt-in per thread via
   `net.allow_rescue()`, which only onboarding enters (it used to fire on
   every challenged poll; review 2026-12-08). A challenged poll stops at
   rung 3 and records `challenged`.
   — re-scoped 2026-11-15 with auto re-fit: suspect/stale/cooldown branches
   are all zero-LLM tested; a `stale` event hands off to exactly ONE bounded
   onboarding cycle and the 24h cooldown caps the burn.
5. Rescue model may only click texts present in the code-collected snapshot;
   unknown action / garbage JSON / LLM error ⇒ give_up, never more autonomy.
   `test_browser.py` gate suite.
6. A challenge makes exactly 2 HTTP calls (initial + one delayed retry).
   `test_challenge_retries_once_then_degrades_to_browser`
7. Host backoff doubles and caps; a successful fetch clears it.
   `test_db.py`, `test_scheduler.py`
8. `evaluate.py` must never import `llm` or `browser`. (review — the token
   discipline test is the mechanical backstop)
9. One SQLite connection per thread; the scheduler and the health monitor
   each open their own. (review)
   Fetches have a TOTAL download deadline (`fetch.total_timeout_seconds`, 60)
   and a size cap (`fetch.max_bytes`): requests' timeout is per read, so a
   trickling server could hold a tick forever. `test_trickling_server_hits_total_deadline`
10. Frontend contract: every `$()` id in app.js exists in the template; every
    `data-act` has a handler; overlays ship hidden; innerHTML only with
    `esc()`. `test_ui_contract.py` — wire it, never weaken it.
11. Email is edge-triggered for condition specs. `test_change_triggers_once_email_on_transition`
12. Editing url/intent always resets the watch to `pending` (spec was fitted
    to the old page) — but only a REAL change does: the edit sheet always
    sends both fields, and a rename/retime must keep the detector. A new
    detector starts a new hash baseline (`set_spec(clear_baseline=True)` on
    onboarding success). Resuming a watch with no spec re-fits it; resuming
    a pending/refitting watch is a 409. `test_update_fields_and_reonboard_trigger`,
    `test_edit_sheet_save_without_url_change_keeps_detector`,
    `test_onboard_success_resets_hash_baseline`, `test_edit_watch_sheet` (browser tier)
13. Check verdicts read as sentences (`not yet — still shows: …`,
    `yes — found: …`); raw needles stay in `matched_json`, never in the row
    text alone. (review — `test_ui_real` asserts the labelled row)
14. `watches.name` is display-only: defaults to the url, editable without
    re-fitting the detector (only url/intent edits re-fit).
    `test_add_and_update_name`, `test_name_migration_backfills`
15. Hermetic tests never write the repo's `./config.json`: conftest sets
    `WATCHER_TEST_MODE=1` (create_app refuses implicit saves) and passes an
    explicit tmp config path. `test_settings_put_never_writes_repo_config`,
    `test_test_mode_blocks_implicit_config_write`. This is the sandbox-
    fingerprint rule: a hermetic run once clobbered the LIVE instance's
    config (2026-11-15) — treat any new file-writing route the same way.

## Model provenance (the onboarding/rescue LLM the APP calls)

| field | value |
|---|---|
| endpoint | self-hosted vLLM, OpenAI-compatible (URL lives in gitignored config.json — never in this repo) |
| model id / publisher | served id `qwen3.8-flash-next` (open weights) as of 2026-11-15 — **a thinking model**: it burns the reply budget on reasoning first, so `llm.max_tokens` matters (default 4000, live 8000); vLLM returns the chain of thought under `reasoning` |
| tools it is allowed | text-in/text-out only. Rung-4 rescue: click-a-seen-text / wait / give_up via `browser.rescue`'s allowlist — no type/submit/navigate exists to ask for |
| probed | not run through `model-probe.py` (the app never gives it bash/browser-cloud tools; the rescue gate is the defense) |
| authored code | this project was written by a coding agent; treat AI-authored code under the usual secret-scan gate |

If you swap the default endpoint/model, update this table. The fetched page
is untrusted input: the gate is what the code permits, not the model's
reasoning trace (`agent-egress-defense` doctrine).

## Conventions

- New outbound requests go through `net.py` only — never a bare `requests.get`
  elsewhere; it stays the single seam tests monkeypatch.
- Keep `requests.get` patchable and fake-response-tolerant (`getattr`-guard
  `.cookies`); retry knobs stay inert until `net.configure()`.
- Timestamps are UTC ISO strings from `db.now_iso()`; they sort lexicographically.
- New routes: hygiene helpers (`_body/_str/_int/_bool/_url`) + whitelist fields;
  fuzz them in `test_api.py`.
- Frontend: delegation via `data-act` on containers, `esc()` everything,
  no new ids in rendered content.
- Commit style: imperative, terse ("watcher: cap rescue steps at 4").

## Known issues / TODOs

- **No auth** — deliberate; README warns. Perimeter owns it.
- Re-fitting or editing the url/intent of a **paused** watch resumes it (the
  watch goes `pending` and the scheduler's onboarding ends at `ready`).
  Acceptable for single-user; a `paused`-aware onboarding finish is the fix
  if it ever bites.
- The manual **check-now** route runs the fetch ladder synchronously in the
  request thread — with the browser rungs enabled against a slow site it can
  block that request for ~50 s (browser timeout + settle; no rescue on polls).
- `rescue_wall_seconds` (45) now bounds each rescue LLM call too (the call
  gets the remaining budget as its timeout). A thinking model that needs
  longer than that per step just gives up — raise the knob, don't remove it.
- Rungs 2-4 (browser ladder) have never fired against a real live challenge —
  see Unverified. Treat "browser rung works" as test-proven only.
- Cookie jar + browser cooldown are in-memory: a restart re-learns cookies.
  Persisting the jar to the DB is the obvious next step if challenges bite.
- **Onboarding retries transient failures** (review 2026-12-08: one timeout
  or challenge while adding a watch used to land it in `needs_review` for
  good): fetch failures, outage/bot-wall pages on re-fit, JS skeletons, and
  an unreachable LLM keep the status (`pending`/`refitting`, old spec kept)
  and retry on `onboard.RETRY_BACKOFF_MINUTES` (15/30/60/120/240 — ~7.75 h)
  via `next_check_at` + `watches.onboard_attempts`; only then `needs_review`.
  Deterministic failures (cross-check, invalid spec, `LLMBudgetError`) go
  straight to `needs_review` — retrying them only burns tokens. Re-fit
  health alarms key off an *overdue* attempt, not the age of the re-fit.
  Once in `needs_review`, a human still clicks re-fit (no nightly retry).
- `checks` history prunes to 500/watch; no UI pagination (fine at this scale).
- Gmail send is fire-and-forget: no retry queue if the network is down at
  trigger moment (the detail records `EMAIL FAILED`; the check itself is kept).
- Interval select is fixed options; arbitrary cron-like schedules not built.
- **Hash mode only diffs real pages**: an outage/bot-wall 200 (`looks_unreal`)
  or a JS skeleton records `unreal`, emails nothing and leaves the baseline
  alone (it used to email "changed" into the outage and again out of it).
  Cost: a genuinely tiny page (< 300 non-whitespace chars of HTML) can't be
  hash-watched — `blind_streak` says so after 5 polls. Hash specs skip the
  `current_met` comparison (never "met" without a baseline). Hash mode still
  fires on any visible-text churn (timestamps, rotating "recommended"
  blocks) — inherent; the prompt reserves it for "any change" intents.

## Testing limitations / unverified

- **Bot ladder rungs 2-4 never met a live challenge**: graination returns 200
  at rung 0 from this box (verified 2026-11-15), so persistent-context
  Chrome, consent rules, and the rescue only have fake-page coverage. If a
  site starts challenging, check `logs/watcher.log` for the rung reached
  before believing anything.
- **Live Gmail send VERIFIED 2026-11-15** (was the last unverified path):
  forced hash-mode change on a throwaway DB + local page (Nick ran
  `/tmp/force_email_test.py` from his own shell — the meta-guard correctly
  blocks agents from the credentials dir); token refresh + send succeeded,
  Gmail msg id `1a1e3f598cd019f3`, `PASS — real email sent`. Nick saw the
  run output; explicit "it rendered in my inbox" was not separately
  reported, so treat display as near-certain-but-unstated.
- Live onboarding verified against the house vLLM endpoint: graination spec
  on schema.org availability, cross-check passed, manual check returned
  "not yet — still shows: schema.org/OutOfStock", and auto-naming produced
  "Reflx Lab Double-X 5222 — back in stock" (throwaway instance, 2026-11-15).
  One endpoint flake (empty reply) was caught live and is now retried.
  Not a statistical sample.
- The ui tier ran headless on this box only; no real-device/phone check of
  the mobile shell (Playwright 390px assertions stand in).
- Rung-4 wall-clock cap (45 s) is unit-tested with patched sleep, not real
  timing.

## Do-not-touch list

- `check_once()` failure semantics (blocked/challenged/error/ok) — every
  branch has a test and a reason; changing one needs Nick's OK.
- The rescue allowlist in `browser.py` (actions, caps, snapshot-verified
  clicks) — this is the security boundary for untrusted pages.
- `evaluate.py` staying LLM-free; `net.py` staying the only outbound path.
- The rigid mobile shell CSS block (iOS scars annotated inline).
- `config.py` secret masking + the "api_key not UI-editable" rule.
- `.githooks/pre-push` and `scripts/gate.sh`.

## Guardrails in effect

- REAL: pre-push hook runs `scripts/gate.sh` (both tiers + lint) and
  `scripts/secret-scan.sh`. `gh auth status` must show `nkavassalis`; org
  confirmed as `nkavassalis`; visibility public by Nick's request.
- Commit identity: author must be `Nick Kavassalis <nick@kavassalis.com>` —
  the house git identity, also pinned repo-locally (`git config user.*`).
  Never invent a noreply email: `nick@users.noreply.github.com` belongs to a
  DIFFERENT GitHub account (login `nick`) and silently mis-attributes commits
  (scar 2026-11-15; fixed by author rewrite + force-with-lease).
- The repo contains **no internal IPs/hostnames/paths** — the real LLM
  endpoint and LAN bind live only in gitignored `config.json` / the
  environment. The graination URL is an approved example (Nick, 2026-11-15).
- Public-forever: no secrets, hostnames, IPs, home paths, topology, or live
  user data in any tracked file, ever. Scan `git diff --cached` before committing.
