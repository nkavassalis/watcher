"""Onboarding: LLM spec drafting, the current_met cross-check, the auto-name
suggestion, and outcomes. The LLM is always scripted — the hermetic tier never
touches a real endpoint.
"""
import json

from watcher import db as dbmod
from watcher import llm, net, onboard
from watcher.net import FetchResult

STOCK_HTML = ('<html><script type="application/ld+json">'
              '{"availability":"http://schema.org/OutOfStock"}</script>'
              "<body><h1>Double X</h1><p>Out of stock</p></body></html>")

GOOD_SPEC = {"mode": "condition", "present": ["In stock"], "absent": ["Out of stock"],
             "min_present": 1, "current_met": False, "notes": "stock check",
             "name": "Double X — back in stock"}


def _script_llm(monkeypatch, replies):
    calls = {"n": 0, "prompts": []}

    def fake_chat_json(cfg, messages, **kw):
        calls["prompts"].append(messages[-1]["content"])
        reply = replies[calls["n"]] if calls["n"] < len(replies) else replies[-1]
        calls["n"] += 1
        if isinstance(reply, Exception):
            raise reply
        return dict(reply)

    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    return calls


def _fake_fetch(monkeypatch, result):
    monkeypatch.setattr(net, "fetch", lambda url: result)


# ---- build_spec -------------------------------------------------------------

def test_build_spec_happy_path(monkeypatch):
    calls = _script_llm(monkeypatch, [GOOD_SPEC])
    spec, name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                         "https://x.example/p", "back in stock", STOCK_HTML)
    assert err is None and spec["mode"] == "condition"
    assert spec["present"] == ["In stock"]
    assert "current_met" not in spec and "name" not in spec   # popped, not stored in the spec
    assert name == "Double X — back in stock"
    assert calls["n"] == 1


def test_build_spec_name_is_sanitized(monkeypatch):
    weird = dict(GOOD_SPEC, name="  Reflx   Lab\nDouble  X  " + "y" * 100)
    _script_llm(monkeypatch, [weird])
    _, name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                      "https://x.example/p", "i", STOCK_HTML)
    assert err is None
    assert name == "Reflx Lab Double X " + "y" * (60 - len("Reflx Lab Double X "))
    assert len(name) == 60

    _script_llm(monkeypatch, [dict(GOOD_SPEC, name=42)])
    _, name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                      "https://x.example/p", "i", STOCK_HTML)
    assert err is None and name is None          # junk name is dropped, spec still fine


def test_build_spec_cross_check_forces_correction(monkeypatch):
    wrong = dict(GOOD_SPEC, current_met=True)         # claims in-stock on an OOS page
    calls = _script_llm(monkeypatch, [wrong, GOOD_SPEC])
    spec, _name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                          "https://x.example/p", "back in stock", STOCK_HTML)
    assert err is None and calls["n"] == 2
    assert "disagreed" in calls["prompts"][1]          # feedback round happened


def test_build_spec_gives_up_after_two_disagreements(monkeypatch):
    wrong = dict(GOOD_SPEC, current_met=True)
    _script_llm(monkeypatch, [wrong, wrong])
    spec, _name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                          "https://x.example/p", "back in stock", STOCK_HTML)
    assert spec is None and "cross-check" in err


def test_build_spec_rejects_invalid_then_accepts_fixed(monkeypatch):
    junk = {"mode": "regex", "pattern": ".*", "current_met": False}
    calls = _script_llm(monkeypatch, [junk, GOOD_SPEC])
    spec, _name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                          "https://x.example/p", "back in stock", STOCK_HTML)
    assert err is None and calls["n"] == 2


def test_build_spec_llm_error_returns_error(monkeypatch):
    _script_llm(monkeypatch, [llm.LLMError("endpoint down")])
    spec, name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                         "https://x.example/p", "i", STOCK_HTML)
    assert spec is None and name is None and "endpoint down" in err


def test_build_spec_recovers_from_transient_llm_flake(monkeypatch):
    """One empty/garbage reply (the 2026-11-15 vLLM live flake) must not abort
    onboarding — the retry round fixes it."""
    calls = _script_llm(monkeypatch, [llm.LLMError("no JSON object in model reply: ''"),
                                      GOOD_SPEC])
    spec, name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                         "https://x.example/p", "back in stock", STOCK_HTML)
    assert err is None and spec is not None and name == "Double X — back in stock"
    assert calls["n"] == 2 and "unusable" in calls["prompts"][1]


def test_build_spec_missing_current_met_is_corrected(monkeypatch):
    no_pred = {k: v for k, v in GOOD_SPEC.items() if k != "current_met"}
    calls = _script_llm(monkeypatch, [no_pred, GOOD_SPEC])
    spec, _name, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                          "https://x.example/p", "i", STOCK_HTML)
    assert err is None and calls["n"] == 2


def test_page_digest_includes_jsonld(monkeypatch):
    digest = onboard.page_digest(STOCK_HTML, 3000)
    assert "schema.org/OutOfStock" in digest and "Double X" in digest


# ---- onboard.onboard: the auto-name policy ------------------------------------

def test_onboard_success_sets_auto_name(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "back in stock", 1440, 1)
    assert w["name"] is None                              # unnamed until the LLM pass
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    up = onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                         dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "ready"
    assert up["name"] == "Double X — back in stock" and up["name_is_auto"] == 1
    assert json.loads(up["spec_json"])["absent"] == ["Out of stock"]
    assert dbmod.list_checks(conn, w["id"])[0]["detail"] == "detector fitted; watching"


def test_onboard_never_overwrites_user_name(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1, name="My film watch")
    dbmod.update_watch(conn, w["id"], {"name_is_auto": 0})
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    up = onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                         dbmod.get_watch(conn, w["id"]))
    assert up["name"] == "My film watch" and up["name_is_auto"] == 0


def test_onboard_refit_refreshes_auto_name(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1, name="Old auto name")
    dbmod.update_watch(conn, w["id"], {"name_is_auto": 1})
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    up = onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                         dbmod.get_watch(conn, w["id"]))
    assert up["name"] == "Double X — back in stock" and up["name_is_auto"] == 1


def test_onboard_legacy_name_equals_url_gets_replaced(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1, name="https://x.example/p")
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    up = onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                         dbmod.get_watch(conn, w["id"]))
    assert up["name"] == "Double X — back in stock"


def _exhaust_retries(conn, wid):
    conn.execute("UPDATE watches SET onboard_attempts=? WHERE id=?",
                 (len(onboard.RETRY_BACKOFF_MINUTES), wid))
    conn.commit()
    return dbmod.get_watch(conn, wid)


def test_onboard_transient_fetch_failure_retries_with_backoff(conn, monkeypatch):
    """A challenge/timeout while adding a watch is not fatal: waiting IS the
    retry. The watch stays pending, the next attempt is scheduled out."""
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
    _fake_fetch(monkeypatch, FetchResult(url="u", status="challenged", code=403, rung=1))
    up = onboard.onboard({"llm": {}}, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "pending" and up["onboard_attempts"] == 1
    assert up["next_check_at"] > dbmod.iso_plus(14)
    assert dbmod.pending_onboarding(conn) == []          # backoff honoured
    row = dbmod.list_checks(conn, w["id"])[0]
    assert row["status"] == "challenged" and "retrying in 15 min" in row["detail"]
    # second failure doubles the wait
    up = onboard.onboard({"llm": {}}, conn, up)
    assert up["onboard_attempts"] == 2 and up["next_check_at"] > dbmod.iso_plus(29)


def test_onboard_fetch_failure_needs_review_after_retries(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
    _fake_fetch(monkeypatch, FetchResult(url="u", status="challenged", code=403, rung=1))
    up = onboard.onboard({"llm": {}}, conn, _exhaust_retries(conn, w["id"]))
    assert up["status"] == "needs_review" and up["onboard_attempts"] == 0
    assert "could not fetch" in up["onboard_error"] and "gave up" in up["onboard_error"]
    assert dbmod.list_checks(conn, w["id"])[0]["status"] == "challenged"


def test_onboard_llm_outage_retries_then_needs_review(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    calls = _script_llm(monkeypatch, [llm.LLMError("unreachable")])
    cfg = {"llm": {"max_html_chars": 4000}}
    up = onboard.onboard(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "pending" and up["onboard_attempts"] == 1
    up = onboard.onboard(cfg, conn, _exhaust_retries(conn, w["id"]))
    assert up["status"] == "needs_review" and "unreachable" in up["onboard_error"]
    assert calls["n"] == 4                               # 2 per attempt, bounded


def test_onboard_deterministic_failures_do_not_retry(conn, monkeypatch):
    """A cross-check failure or a starved thinking model gives the same answer
    next time: straight to needs_review, no LLM burn on a retry loop."""
    cfg = {"llm": {"max_html_chars": 4000}}
    for replies in ([dict(GOOD_SPEC, current_met=True)] * 2,
                    [llm.LLMBudgetError("exhausted the budget")]):
        w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
        _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                             text=STOCK_HTML, rung=0))
        _script_llm(monkeypatch, replies)
        up = onboard.onboard(cfg, conn, dbmod.get_watch(conn, w["id"]))
        assert up["status"] == "needs_review", replies


def test_onboard_success_resets_hash_baseline(conn, monkeypatch):
    """A url edit / re-fit fits a NEW detector: the old page's fingerprint
    must not survive, or the first poll is a false 'changed' email."""
    w = dbmod.create_watch(conn, "https://x.example/p", "any change", 1440, 1)
    conn.execute("UPDATE watches SET baseline_hash='old-page-fingerprint' WHERE id=?",
                 (w["id"],))
    conn.commit()
    _fake_fetch(monkeypatch, FetchResult(url="u", status="ok", code=200,
                                         text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    up = onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                         dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "ready" and up["baseline_hash"] is None


def test_onboard_fetch_may_use_rescue(conn, monkeypatch):
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
    flags = []
    monkeypatch.setattr(net, "fetch", lambda url: flags.append(net.rescue_allowed())
                        or FetchResult(url=url, status="ok", code=200,
                                       text=STOCK_HTML, rung=0))
    _script_llm(monkeypatch, [GOOD_SPEC])
    onboard.onboard({"llm": {"max_html_chars": 4000}}, conn,
                    dbmod.get_watch(conn, w["id"]))
    assert flags == [True] and not net.rescue_allowed()



def test_cross_check_rejects_spec_blind_on_day_one(monkeypatch):
    """Model says NOT met and we agree — but only because nothing matches.
    That detector is blind from the start; it gets a correction round."""
    blind = dict(GOOD_SPEC, absent=["Temporarily unavailable"])
    calls = _script_llm(monkeypatch, [blind, GOOD_SPEC])
    spec, _n, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                       "https://x.example/p", "back in stock", STOCK_HTML)
    assert err is None and calls["n"] == 2
    assert "none of your absent needles" in calls["prompts"][1]
    assert spec["absent"] == ["Out of stock"]


def test_cross_check_rejects_code_only_needles(monkeypatch):
    html = STOCK_HTML.replace("<body>", "<body><script>var t={sold:'Sold out'}</script>")
    theme = dict(GOOD_SPEC, absent=["Sold out"])
    calls = _script_llm(monkeypatch, [theme, theme])
    spec, _n, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                       "https://x.example/p", "back in stock", html)
    assert spec is None and "JavaScript" in err and calls["n"] == 2


def test_cross_check_accepts_met_spec_without_absent_hits(monkeypatch):
    """When the condition IS met the absent needles are rightly missing."""
    restock = STOCK_HTML.replace("OutOfStock", "InStock").replace(
        "Out of stock", "In stock")
    _script_llm(monkeypatch, [dict(GOOD_SPEC, current_met=True)])
    spec, _n, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                       "https://x.example/p", "back in stock", restock)
    assert err is None and spec is not None



def test_hash_spec_skips_current_met_cross_check(monkeypatch):
    """A hash spec has no baseline at fit time, so it is never 'met' locally;
    a model answering current_met=true (or omitting it) must not fail."""
    for pred in (True, False, None):
        reply = {"mode": "hash", "notes": "any change", "name": "Page"}
        if pred is not None:
            reply["current_met"] = pred
        calls = _script_llm(monkeypatch, [reply])
        spec, _n, err = onboard.build_spec({"llm": {"max_html_chars": 4000}},
                                           "https://x.example/p", "any change",
                                           STOCK_HTML)
        assert err is None and spec["mode"] == "hash" and calls["n"] == 1, pred
