"""Scheduler + check_once: the single pending-vs-error decision point,
edge-triggered email, host backoff wiring, error retry cap, and the
zero-LLM-calls-on-poll token discipline.
"""
import json

import pytest
from conftest import inert_cfg

from watcher import db as dbmod
from watcher import llm, net, notify
from watcher.net import FetchResult
from watcher.scheduler import HealthMonitor, Scheduler, check_once, health_pass

STOCK_HTML = "<html><body><p>Out of stock</p></body></html>"
RESTOCK_HTML = "<html><body><p>In stock — add to cart</p></body></html>"

SPEC = {"mode": "condition", "present": ["In stock"], "absent": ["Out of stock"],
        "min_present": 1, "notes": ""}
HASH_SPEC = {"mode": "hash", "present": [], "absent": [], "min_present": 1, "notes": ""}


@pytest.fixture()
def cfg():
    c = inert_cfg()
    c["email"].update({"enabled": True, "to": "nick@example.com"})
    return c


def _page(text):
    """A realistic-size page: hash watches (rightly) refuse to diff a <300-char
    stub, which is what an outage interstitial looks like."""
    return ("<html><body><h1>" + text + "</h1>"
            + "<p>Ordinary page furniture that does not change.</p>" * 8
            + "</body></html>")


def _ready_watch(conn, spec=SPEC, url="https://x.example/p", iv=1440, notify_email=1):
    w = dbmod.create_watch(conn, url, "back in stock", iv, notify_email)
    dbmod.set_spec(conn, w["id"], json.dumps(spec), "ready")
    return dbmod.get_watch(conn, w["id"])


def _fetch_ok(monkeypatch, html, rung=0):
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="ok", code=200,
                                                text=html, rung=rung))


def _sent(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send",
                        lambda cfg, subject, body, html=False: sent.append(
                            (subject, body)) or "msgid1")
    return sent


# ---- happy paths -------------------------------------------------------------

def test_unchanged_check_schedules_next_interval(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    _fetch_ok(monkeypatch, STOCK_HTML)
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "ok" and up["fail_streak"] == 0
    assert up["next_check_at"] > dbmod.now_iso()          # ~24h out
    assert dbmod.list_checks(conn, w["id"])[0]["rung"] == 0


def test_change_triggers_once_email_on_transition(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    sent = _sent(monkeypatch)
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "changed" and len(sent) == 1
    assert "x.example" in sent[0][0] and "emailed" in up["last_detail"]
    # still in stock next check: condition remains met -> NO second email (edge trigger)
    up2 = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up2["last_status"] == "changed" and len(sent) == 1


@pytest.mark.parametrize("blip", [
    FetchResult(url="u", status="error", error="timeout"),
    FetchResult(url="u", status="challenged", code=403, rung=1),
    FetchResult(url="u", status="blocked", code=429, rung=0),
])
def test_transient_failure_does_not_rearm_edge_trigger(conn, cfg, monkeypatch, blip):
    """in stock -> one failed fetch -> still in stock = ONE email, not two."""
    w = _ready_watch(conn)
    sent = _sent(monkeypatch)
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    check_once(cfg, conn, w)
    monkeypatch.setattr(net, "fetch", lambda url: blip)
    check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    dbmod.clear_host_block(conn, dbmod._host_of(w["url"]))
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["last_status"] == "changed" and len(sent) == 1


def test_edge_trigger_rearms_after_condition_clears(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    sent = _sent(monkeypatch)
    for html in (RESTOCK_HTML, STOCK_HTML, RESTOCK_HTML):
        _fetch_ok(monkeypatch, html)
        check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert len(sent) == 2                       # sold out in between: a new episode


def test_hash_mode_emails_every_change(conn, cfg, monkeypatch):
    w = _ready_watch(conn, spec=HASH_SPEC)
    sent = _sent(monkeypatch)
    _fetch_ok(monkeypatch, _page("version 1"))
    check_once(cfg, conn, w)                                # baseline, no email
    _fetch_ok(monkeypatch, _page("version 2"))
    check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    _fetch_ok(monkeypatch, _page("version 3"))
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert len(sent) == 2 and up["last_status"] == "changed"


def test_notify_email_off_sends_nothing(conn, cfg, monkeypatch):
    w = _ready_watch(conn, notify_email=0)
    sent = _sent(monkeypatch)
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    check_once(cfg, conn, w)
    assert sent == []


def test_email_failure_is_recorded_not_fatal(conn, cfg, monkeypatch):
    w = _ready_watch(conn)

    def boom(cfg_, subject, body, html=False):
        raise notify.NotifyError("gmail tokens missing")

    monkeypatch.setattr(notify, "send", boom)
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "changed"           # the check itself succeeded
    assert "EMAIL FAILED" in up["last_detail"]


# ---- failure paths -------------------------------------------------------------

def test_error_caps_retry_at_one_hour(conn, cfg, monkeypatch):
    w = _ready_watch(conn, iv=10080)                 # weekly watch, transient error
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="error", error="timeout"))
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "error" and up["fail_streak"] == 1
    # next check within the hour, not next week
    assert up["next_check_at"] <= dbmod.iso_plus(61)


def test_blocked_pauses_the_host(conn, cfg, monkeypatch):
    w = _ready_watch(conn, url="https://mean.example/p")
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="blocked", code=403))
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "blocked"
    assert dbmod.host_blocked(conn, "mean.example", dbmod.now_iso())
    assert dbmod.due_watches(conn, dbmod.now_iso()) == []


def test_blocked_host_backoff_doubles(conn, cfg, monkeypatch):
    w = _ready_watch(conn, url="https://mean.example/p")
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="blocked", code=429))
    check_once(cfg, conn, w)
    row = conn.execute("SELECT fail_streak FROM hosts WHERE host='mean.example'").fetchone()
    assert row["fail_streak"] == 1
    check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    row = conn.execute("SELECT fail_streak FROM hosts WHERE host='mean.example'").fetchone()
    assert row["fail_streak"] == 2


def test_challenged_keeps_user_interval(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="challenged", code=403))
    up = check_once(cfg, conn, w)
    assert up["last_status"] == "challenged"
    assert up["next_check_at"] > dbmod.iso_plus(1439)   # waiting IS the retry


def test_successful_fetch_clears_host_block(conn, cfg, monkeypatch):
    w = _ready_watch(conn, url="https://grumpy.example/p")
    dbmod.note_host_block(conn, "grumpy.example", 60, 60)
    _fetch_ok(monkeypatch, STOCK_HTML)
    check_once(cfg, conn, w)
    assert not dbmod.host_blocked(conn, "grumpy.example", dbmod.now_iso())


def test_corrupt_spec_sends_watch_to_needs_review(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    conn.execute("UPDATE watches SET spec_json='{broken' WHERE id=?", (w["id"],))
    conn.commit()
    _fetch_ok(monkeypatch, STOCK_HTML)
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "needs_review"


# ---- token discipline -------------------------------------------------------------

def test_periodic_check_makes_zero_llm_calls(conn, cfg, monkeypatch):
    def never(*a, **k):
        raise AssertionError("poll path must not call the LLM")

    monkeypatch.setattr(llm, "chat", never)
    monkeypatch.setattr(llm, "chat_json", never)
    monkeypatch.setattr(llm, "_post", never)
    w = _ready_watch(conn)
    rescue_flags = []
    monkeypatch.setattr(net, "fetch", lambda url: rescue_flags.append(
        net.rescue_allowed()) or FetchResult(url=url, status="ok", code=200,
                                             text=RESTOCK_HTML, rung=0))
    check_once(cfg, conn, w)                          # must not raise
    assert rescue_flags == [False]                    # rung 4 (LLM rescue) is off
    _fetch_ok(monkeypatch, STOCK_HTML)
    check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))


# ---- scheduler loop -------------------------------------------------------------

def test_tick_once_onboards_pending_and_checks_due(conn, cfg, monkeypatch):
    pending = dbmod.create_watch(conn, "https://a.example/p", "i", 1440, 0)
    due = _ready_watch(conn, url="https://b.example/p")
    dbmod.schedule_next(conn, due["id"], 0)
    calls = []
    monkeypatch.setattr(net, "fetch",
                        lambda url: FetchResult(url=url, status="ok", code=200,
                                                text=STOCK_HTML, rung=0))

    def fake_onboard(cfg_, conn_, w):
        calls.append(("onboard", w["id"]))
        return dbmod.set_spec(conn_, w["id"], json.dumps(SPEC), "ready")

    import watcher.scheduler as schedmod
    monkeypatch.setattr(schedmod.onboard, "onboard", fake_onboard)
    s = Scheduler(lambda: cfg, dbmod.path_of(conn))
    s.tick_once()
    assert ("onboard", pending["id"]) in calls
    assert dbmod.get_watch(conn, pending["id"])["status"] == "ready"
    assert dbmod.get_watch(conn, due["id"])["last_status"] == "ok"


def test_tick_once_survives_crashing_check(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    dbmod.schedule_next(conn, w["id"], 0)

    def boom(url):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(net, "fetch", boom)
    s = Scheduler(lambda: cfg, dbmod.path_of(conn))
    s.tick_once()                                     # must not raise
    got = dbmod.get_watch(conn, w["id"])
    assert got["last_status"] == "error" and "check crashed" in got["last_detail"]


# ---- detector fitness: two-strike staleness + auto re-fit --------------------

BLIND_HTML = ("<html><head><title>Redesigned shop</title></head><body>"
              + "<p>The shop has been redesigned; nothing here mentions stock.</p>" * 8
              + "</body></html>")
assert len(BLIND_HTML) >= 300          # must read as a real page, not an outage stub
OUTAGE_HTML = "<html><body>503 Service Unavailable</body></html>"
# realistic-size restocked page: the re-fit sanity gate (rightly) refuses to
# fit a detector to a 48-char stub, so refit-success fixtures must look real
RESTOCK_REAL = ("<html><head><title>Double X film</title></head><body>"
                + "<p>In stock — add to cart</p>"
                + "<p>Graination camera shop, 35mm black and white film.</p>" * 5
                + "</body></html>")
assert len(RESTOCK_REAL) >= 300


def _no_llm(monkeypatch):
    def never(*a, **k):
        raise AssertionError("this path must not call the LLM")
    monkeypatch.setattr(llm, "chat_json", never)
    monkeypatch.setattr(llm, "chat", never)


def _refitting_watch(conn, spec=SPEC, notify_email=1, auto_refit_at=None,
                     exhausted=False):
    """exhausted=True: the transient-retry schedule is used up, so the next
    transient failure is final (needs_review + FAILED email)."""
    from watcher import onboard
    w = _ready_watch(conn, spec=spec, notify_email=notify_email)
    conn.execute("UPDATE watches SET status='refitting', auto_refit_at=?,"
                 " onboard_attempts=? WHERE id=?",
                 (auto_refit_at or dbmod.now_iso(),
                  len(onboard.RETRY_BACKOFF_MINUTES) if exhausted else 0, w["id"]))
    conn.commit()
    return dbmod.get_watch(conn, w["id"])


def _age_last_check(conn, wid, hours=2):
    """Backdate the newest check row: the second blind strike only counts
    once the first sighting is a poll interval old (capped at 1h)."""
    conn.execute("UPDATE checks SET ts=? WHERE id=(SELECT MAX(id) FROM checks"
                 " WHERE watch_id=?)", (dbmod.iso_minus(hours), wid))
    conn.commit()


def _llm_ok(monkeypatch):
    calls = {"n": 0}

    def fake(cfg, messages):
        calls["n"] += 1
        return {"mode": "condition", "present": ["In stock"],
                "absent": ["Out of stock"], "min_present": 1,
                "current_met": True, "notes": "refitted"}
    monkeypatch.setattr(llm, "chat_json", fake)
    return calls


def test_first_blind_poll_is_suspect_only(conn, cfg, monkeypatch):
    _no_llm(monkeypatch)
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    _fetch_ok(monkeypatch, BLIND_HTML)
    up = check_once(cfg, conn, w)
    assert up["status"] == "ready"
    assert dbmod.list_checks(conn, w["id"])[0]["status"] == "suspect"
    assert sent == []                                   # no drama on 1/2


def test_two_consecutive_blind_polls_queue_refit(conn, cfg, monkeypatch):
    _no_llm(monkeypatch)
    w = _ready_watch(conn)
    _fetch_ok(monkeypatch, BLIND_HTML)
    check_once(cfg, conn, w)
    _age_last_check(conn, w["id"])
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "refitting" and up["auto_refit_at"] is not None
    assert dbmod.list_checks(conn, w["id"])[0]["status"] == "stale"
    # the queued watch is picked up by the onboarding pass
    assert [x["id"] for x in dbmod.pending_onboarding(conn)] == [w["id"]]


def test_outage_pages_never_count_toward_staleness(conn, cfg, monkeypatch):
    _no_llm(monkeypatch)
    w = _ready_watch(conn)
    _fetch_ok(monkeypatch, OUTAGE_HTML)
    check_once(cfg, conn, w)
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    rows = dbmod.list_checks(conn, w["id"])
    assert up["status"] == "ready"                      # no refit on an outage
    assert rows[0]["status"] == "unreal" and rows[1]["status"] == "unreal"


def test_appearance_only_spec_is_never_blind(conn, cfg, monkeypatch):
    """present-only specs legitimately have zero hits while waiting."""
    _no_llm(monkeypatch)
    spec = {"mode": "condition", "present": ["In stock"], "absent": [],
            "min_present": 1, "notes": ""}
    w = _ready_watch(conn, spec=spec)
    _fetch_ok(monkeypatch, BLIND_HTML)
    check_once(cfg, conn, w)
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "ready"
    rows = dbmod.list_checks(conn, w["id"])
    assert rows[0]["status"] == "ok" and rows[1]["status"] == "ok"


def test_refit_success_fits_new_spec_and_emails(conn, cfg, monkeypatch):
    from watcher import onboard
    w = _refitting_watch(conn)
    _fetch_ok(monkeypatch, RESTOCK_REAL)
    calls = _llm_ok(monkeypatch)
    sent = _sent(monkeypatch)
    up = onboard.onboard(cfg, conn, w)
    assert up["status"] == "ready" and "In stock" in up["spec_json"]
    assert calls["n"] == 1                              # exactly one LLM cycle
    assert len(sent) == 1 and "succeeded" in sent[0][0]


def test_refit_failure_keeps_old_spec_and_emails(conn, cfg, monkeypatch):
    from watcher import onboard
    w = _refitting_watch(conn, exhausted=True)
    monkeypatch.setattr(net, "fetch", lambda url: FetchResult(
        url=url, status="error", error="connection refused"))
    sent = _sent(monkeypatch)
    up = onboard.onboard(cfg, conn, w)
    assert up["status"] == "needs_review"
    assert up["spec_json"] == w["spec_json"]            # old detector survives
    assert len(sent) == 1 and "FAILED" in sent[0][0]
    assert "old detector was kept" in sent[0][1]


def test_refit_refuses_unreal_page_and_alerts(conn, cfg, monkeypatch):
    """A re-fit that meets an outage or a NEW bot wall must not fit a spec to
    the interstitial — it alerts instead."""
    from watcher import onboard
    w = _refitting_watch(conn, exhausted=True)
    _fetch_ok(monkeypatch, OUTAGE_HTML)
    _no_llm(monkeypatch)                                # LLM never sees garbage
    sent = _sent(monkeypatch)
    up = onboard.onboard(cfg, conn, w)
    assert up["status"] == "needs_review" and up["spec_json"] == w["spec_json"]
    assert len(sent) == 1 and "bot check" in sent[0][1]


def test_refit_cooldown_bounces_to_human(conn, cfg, monkeypatch):
    """Blind again within the cooldown window: no second LLM burn, needs_review."""
    _no_llm(monkeypatch)
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    conn.execute("UPDATE watches SET auto_refit_at=? WHERE id=?",
                 (dbmod.now_iso(), w["id"]))
    conn.commit()
    w = dbmod.get_watch(conn, w["id"])
    _fetch_ok(monkeypatch, BLIND_HTML)
    check_once(cfg, conn, w)
    _age_last_check(conn, w["id"])
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "needs_review"
    assert len(sent) == 1 and "again within" in sent[0][1]


def test_refit_emails_ignore_per_watch_optout(conn, cfg, monkeypatch):
    """Operational alerts are not governed by the change-notification toggle."""
    from watcher import onboard
    w = _refitting_watch(conn, notify_email=0)
    _fetch_ok(monkeypatch, RESTOCK_REAL)
    _llm_ok(monkeypatch)
    sent = _sent(monkeypatch)
    onboard.onboard(cfg, conn, w)
    assert len(sent) == 1 and "succeeded" in sent[0][0]


def test_refit_crash_alerts_human_and_keeps_spec(conn, cfg, monkeypatch):
    from watcher import onboard
    w = _refitting_watch(conn)
    sent = _sent(monkeypatch)

    def boom(cfg, conn, watch):
        raise RuntimeError("llm exploded")
    monkeypatch.setattr(onboard, "onboard", boom)
    Scheduler(lambda: cfg, dbmod.path_of(conn)).tick_once()
    got = dbmod.get_watch(conn, w["id"])
    assert got["status"] == "needs_review" and got["spec_json"] == w["spec_json"]
    assert len(sent) == 1 and "crashed" in sent[0][1]


# ---- watch health watchdog ---------------------------------------------------


def _set_watch(conn, wid, **cols):
    sets = ", ".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE watches SET {sets} WHERE id=?", (*cols.values(), wid))
    conn.commit()


def test_health_needs_review_emails_once_and_rearms(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    dbmod.set_spec(conn, w["id"], None, "needs_review", "cross-check failed")
    health_pass(cfg, conn)
    assert len(sent) == 1 and "needs your review" in sent[0][0]
    assert "cross-check failed" in sent[0][1]
    health_pass(cfg, conn)                                # episode already told
    assert len(sent) == 1
    _set_watch(conn, w["id"], status="ready", last_check_at=dbmod.now_iso())
    health_pass(cfg, conn)                                # recovered: re-arm
    assert dbmod.get_watch(conn, w["id"])["health_alert_kind"] is None
    dbmod.set_spec(conn, w["id"], None, "needs_review", "again")
    health_pass(cfg, conn)
    assert len(sent) == 2                                 # new episode emails


def test_health_not_checked(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn, iv=1440)
    _set_watch(conn, w["id"], last_check_at=dbmod.iso_minus(72))
    health_pass(cfg, conn)
    assert len(sent) == 1 and "has not been checked" in sent[0][0]
    # a host-level block is blind_streak's story to tell, not this one
    _set_watch(conn, w["id"], health_alert_kind=None, health_alert_at=None)
    dbmod.note_host_block(conn, dbmod._host_of(w["url"]), 60, 3600)
    health_pass(cfg, conn)
    assert len(sent) == 1


def test_health_blind_streak_needs_five(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    for _ in range(4):
        dbmod.record_check(conn, w["id"], "challenged")
    health_pass(cfg, conn)
    assert sent == []
    dbmod.record_check(conn, w["id"], "blocked")
    health_pass(cfg, conn)
    assert len(sent) == 1 and "cannot see the page" in sent[0][0]


def test_health_shell_only(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    dbmod.record_check(conn, w["id"], "ok", rung=0, shell=1,
                       detail="no change since last check")
    health_pass(cfg, conn)
    assert len(sent) == 1 and "JavaScript shell" in sent[0][0]
    # a rendered (browser-rung) check clears the ailment
    dbmod.record_check(conn, w["id"], "ok", rung=2, shell=0,
                       detail="no change since last check")
    health_pass(cfg, conn)
    assert dbmod.get_watch(conn, w["id"])["health_alert_kind"] is None


def test_check_once_records_shell_flag(conn, cfg, monkeypatch):
    monkeypatch.setattr(net, "fetch", lambda url: FetchResult(
        url=url, status="ok", code=200, text=BLIND_HTML, rung=0, shell=True))
    # BLIND_HTML has absent needles => suspect path; use hash spec to isolate
    hw = _ready_watch(conn, spec=HASH_SPEC)
    up = check_once(cfg, conn, hw)
    assert up["last_shell"] == 1
    _fetch_ok(monkeypatch, RESTOCK_HTML)
    up = check_once(cfg, conn, dbmod.get_watch(conn, hw["id"]))
    assert up["last_shell"] == 0


def test_health_paused_is_silent(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    _set_watch(conn, w["id"], status="paused", last_check_at=dbmod.iso_minus(720))
    health_pass(cfg, conn)
    assert sent == []


def test_refit_failure_does_not_double_email(conn, cfg, monkeypatch):
    """The re-fit FAILED email IS the alert for that episode; the watchdog
    must not send a second 'needs your review' for the same state."""
    from watcher import onboard
    w = _refitting_watch(conn, exhausted=True)
    monkeypatch.setattr(net, "fetch", lambda url: FetchResult(
        url=url, status="error", error="connection refused"))
    sent = _sent(monkeypatch)
    onboard.onboard(cfg, conn, w)
    assert len(sent) == 1 and "FAILED" in sent[0][0]
    health_pass(cfg, conn)
    assert len(sent) == 1



# ---- JS skeletons are never judged as "the page" ------------------------------

SHELL_PAGE = ("<html><head>" + "<script>var app=function(){return 1};</script>" * 40
              + "</head><body><div id='app'></div></body></html>")


def _fetch_shell(monkeypatch):
    monkeypatch.setattr(net, "fetch", lambda url: FetchResult(
        url=url, status="ok", code=200, text=SHELL_PAGE, rung=0, shell=True))


def test_shell_never_counts_toward_staleness(conn, cfg, monkeypatch):
    """A JS skeleton has no needles; with no browser that must not burn the
    detector and fire an LLM re-fit against the skeleton."""
    _no_llm(monkeypatch)
    w = _ready_watch(conn)
    _fetch_shell(monkeypatch)
    for _ in range(3):
        up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "ready" and up["last_shell"] == 1
    assert {r["status"] for r in dbmod.list_checks(conn, w["id"])} == {"unreal"}


def test_shell_only_alert_fires_for_condition_watch(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    _fetch_shell(monkeypatch)
    check_once(cfg, conn, w)
    health_pass(cfg, conn)
    assert len(sent) == 1 and "JavaScript shell" in sent[0][0]


def test_suspect_row_records_shell_flag_cleared(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    dbmod.record_check(conn, w["id"], "ok", shell=1)
    _fetch_ok(monkeypatch, BLIND_HTML)                  # a real (rendered) blind page
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert dbmod.list_checks(conn, w["id"])[0]["status"] == "suspect"
    assert up["last_shell"] == 0


def test_onboarding_refuses_shell(conn, cfg, monkeypatch):
    from watcher import onboard
    _no_llm(monkeypatch)
    w = dbmod.create_watch(conn, "https://x.example/p", "i", 1440, 1)
    _fetch_shell(monkeypatch)
    up = onboard.onboard(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "pending" and up["spec_json"] is None   # browser cooldown?
    conn.execute("UPDATE watches SET onboard_attempts=99 WHERE id=?", (w["id"],))
    conn.commit()
    up = onboard.onboard(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "needs_review" and "JavaScript" in up["onboard_error"]


def test_refit_refuses_shell_and_keeps_spec(conn, cfg, monkeypatch):
    from watcher import onboard
    _no_llm(monkeypatch)
    sent = _sent(monkeypatch)
    w = _refitting_watch(conn, exhausted=True)
    _fetch_shell(monkeypatch)
    up = onboard.onboard(cfg, conn, w)
    assert up["status"] == "needs_review" and up["spec_json"] == w["spec_json"]
    assert len(sent) == 1 and "FAILED" in sent[0][0]



def test_refit_transient_failure_keeps_refitting_quietly(conn, cfg, monkeypatch):
    """One failed re-fetch during an auto re-fit retries later: old spec kept,
    still refitting, no FAILED email and no health alarm yet."""
    from watcher import onboard
    w = _refitting_watch(conn)
    monkeypatch.setattr(net, "fetch", lambda url: FetchResult(
        url=url, status="error", error="connection refused"))
    sent = _sent(monkeypatch)
    up = onboard.onboard(cfg, conn, w)
    assert up["status"] == "refitting" and up["spec_json"] == w["spec_json"]
    assert up["onboard_attempts"] == 1 and sent == []
    _set_watch(conn, w["id"], updated_at=dbmod.iso_minus(5))   # hours into backoff
    health_pass(cfg, conn)
    assert sent == []                                    # retrying is not "stuck"
    _set_watch(conn, w["id"], next_check_at=dbmod.iso_minus(3))
    health_pass(cfg, conn)                               # an OVERDUE attempt is
    assert len(sent) == 1 and "has not been checked" in sent[0][0]


def test_manual_check_refit_is_due_immediately(conn, cfg, monkeypatch):
    """A blind check-now hours before the next scheduled poll must not leave
    the queued re-fit waiting for the old next_check_at."""
    _no_llm(monkeypatch)
    w = _ready_watch(conn)
    dbmod.schedule_next(conn, w["id"], 600)
    _fetch_ok(monkeypatch, BLIND_HTML)
    dbmod.record_check(conn, w["id"], "suspect")
    _age_last_check(conn, w["id"])
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "refitting"
    assert [x["id"] for x in dbmod.pending_onboarding(conn)] == [w["id"]]



# ---- strike timing + one check per watch at a time ----------------------------

def test_blind_double_click_is_one_strike(conn, cfg, monkeypatch):
    """Two blind check-nows a second apart are one observation, not two —
    no LLM re-fit until the first sighting is a poll interval old."""
    _no_llm(monkeypatch)
    w = _ready_watch(conn, iv=1440)
    _fetch_ok(monkeypatch, BLIND_HTML)
    for _ in range(3):
        up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "ready"
    assert [r["status"] for r in dbmod.list_checks(conn, w["id"])] == ["suspect"] * 3
    assert "too soon" in up["last_detail"]
    # the gap is measured from the FIRST sighting of the streak
    conn.execute("UPDATE checks SET ts=? WHERE id=(SELECT MIN(id) FROM checks"
                 " WHERE watch_id=?)", (dbmod.iso_minus(1.1), w["id"]))
    conn.commit()
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["status"] == "refitting"


def test_strike_gap_scales_down_with_short_intervals(conn, cfg, monkeypatch):
    _no_llm(monkeypatch)
    w = _ready_watch(conn, iv=5)
    _fetch_ok(monkeypatch, BLIND_HTML)
    check_once(cfg, conn, w)
    _age_last_check(conn, w["id"], hours=6 / 60)          # 6 min > 5-min interval
    assert check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))["status"] == "refitting"


def test_concurrent_checks_send_one_email(conn, cfg, monkeypatch):
    """check-now (web thread) racing a scheduled check (scheduler thread)."""
    import threading
    import time as _time
    w = _ready_watch(conn)
    sent = []

    def slow_send(cfg_, subject, body, html=False):     # a real Gmail POST takes ~1 s
        _time.sleep(0.3)
        sent.append(subject)
        return "mid"

    monkeypatch.setattr(notify, "send", slow_send)

    def slow_fetch(url):
        _time.sleep(0.05)
        return FetchResult(url=url, status="ok", code=200, text=RESTOCK_HTML, rung=0)

    monkeypatch.setattr(net, "fetch", slow_fetch)
    path = dbmod.path_of(conn)

    def run():
        c = dbmod.connect(path)
        try:
            check_once(cfg, c, dbmod.get_watch(c, w["id"]))
        finally:
            c.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1
    assert len(dbmod.list_checks(conn, w["id"])) == 2      # both checks did run


def test_check_once_skips_watch_paused_meanwhile(conn, cfg, monkeypatch):
    w = _ready_watch(conn)
    _set_watch(conn, w["id"], status="paused")
    monkeypatch.setattr(net, "fetch", lambda url: (_ for _ in ()).throw(
        AssertionError("a paused watch must not be fetched")))
    assert check_once(cfg, conn, w)["status"] == "paused"


def test_host_blocked_mid_tick_skips_sibling_watch(conn, cfg, monkeypatch):
    a = _ready_watch(conn, url="https://mean.example/a")
    b = _ready_watch(conn, url="https://mean.example/b")
    dbmod.schedule_next(conn, a["id"], 0)
    dbmod.schedule_next(conn, b["id"], 0)
    fetched = []
    monkeypatch.setattr(net, "fetch", lambda url: fetched.append(url) or FetchResult(
        url=url, status="blocked", code=429, rung=0))
    Scheduler(lambda: cfg, dbmod.path_of(conn)).tick_once()
    assert len(fetched) == 1                    # the sibling waited out the block



# ---- hash mode only ever diffs real pages --------------------------------------

@pytest.mark.parametrize("bad", [
    FetchResult(url="u", status="ok", code=200, rung=0,
                text="<html><body>503 Service Unavailable</body></html>"),
    FetchResult(url="u", status="ok", code=200, rung=0, shell=True,
                text="<html><head>" + "<script>var a=1;</script>" * 80
                     + "</head><body><div id=app></div></body></html>"),
])
def test_hash_watch_ignores_outage_and_shell_pages(conn, cfg, monkeypatch, bad):
    """outage/skeleton in between two identical real pages = zero emails
    (it used to be two: 'changed' to the outage, 'changed' back)."""
    w = _ready_watch(conn, spec=HASH_SPEC)
    sent = _sent(monkeypatch)
    _fetch_ok(monkeypatch, _page("version 1"))
    base = check_once(cfg, conn, w)["baseline_hash"]
    monkeypatch.setattr(net, "fetch", lambda url: bad)
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["last_status"] == "unreal" and up["baseline_hash"] == base
    assert up["last_shell"] == int(bad.shell)
    _fetch_ok(monkeypatch, _page("version 1"))
    up = check_once(cfg, conn, dbmod.get_watch(conn, w["id"]))
    assert up["last_status"] == "ok" and sent == []



# ---- the watchdog lives outside the loop it watches -----------------------------

class _FakeSched:
    def __init__(self, alive=True, stopped=False, tick_started=None):
        self._alive, self.stopped, self.tick_started = alive, stopped, tick_started

    def is_alive(self):
        return self._alive


def test_health_monitor_runs_health_pass_without_scheduler(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    dbmod.set_spec(conn, w["id"], None, "needs_review", "cross-check failed")
    HealthMonitor(lambda: cfg, dbmod.path_of(conn), None).tick_once()
    assert len(sent) == 1 and "needs your review" in sent[0][0]


def test_scheduler_tick_no_longer_runs_health(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    dbmod.set_spec(conn, w["id"], None, "needs_review", "x")
    Scheduler(lambda: cfg, dbmod.path_of(conn)).tick_once()
    assert sent == []


def test_health_monitor_alerts_once_on_hung_tick_and_rearms(conn, cfg, monkeypatch):
    import time as _time
    sent = _sent(monkeypatch)
    sched = _FakeSched(tick_started=_time.monotonic() - 3600)
    mon = HealthMonitor(lambda: cfg, dbmod.path_of(conn), sched)
    mon.tick_once()
    mon.tick_once()
    assert len(sent) == 1 and "scheduler is stuck" in sent[0][0]
    assert "running for 60 min" in sent[0][1]
    sched.tick_started = None                           # the tick finished
    mon.tick_once()
    sched.tick_started = _time.monotonic() - 3600       # hangs again: new episode
    mon.tick_once()
    assert len(sent) == 2


def test_health_monitor_alerts_on_dead_scheduler(conn, cfg, monkeypatch):
    sent = _sent(monkeypatch)
    HealthMonitor(lambda: cfg, dbmod.path_of(conn), _FakeSched(alive=False)).tick_once()
    assert len(sent) == 1 and "died" in sent[0][1]
    sent.clear()                                        # a deliberate stop is silent
    HealthMonitor(lambda: cfg, dbmod.path_of(conn),
                  _FakeSched(alive=False, stopped=True)).tick_once()
    assert sent == []


def test_tick_polls_first_and_onboards_one_per_tick(conn, cfg, monkeypatch):
    import watcher.scheduler as schedmod
    p1 = dbmod.create_watch(conn, "https://a.example/1", "i", 1440, 0)
    p2 = dbmod.create_watch(conn, "https://a.example/2", "i", 1440, 0)
    due = _ready_watch(conn, url="https://b.example/p")
    dbmod.schedule_next(conn, due["id"], 0)
    order = []
    monkeypatch.setattr(net, "fetch", lambda url: order.append(("check", url))
                        or FetchResult(url=url, status="ok", code=200,
                                       text=STOCK_HTML, rung=0))

    def fake_onboard(cfg_, conn_, w):
        order.append(("onboard", w["id"]))
        return dbmod.set_spec(conn_, w["id"], json.dumps(SPEC), "ready")

    monkeypatch.setattr(schedmod.onboard, "onboard", fake_onboard)
    s = Scheduler(lambda: cfg, dbmod.path_of(conn))
    s.tick_once()
    assert order == [("check", due["url"]), ("onboard", p1["id"])]
    s.tick_once()
    assert ("onboard", p2["id"]) in order


def test_set_spec_health_marker_is_atomic(conn):
    w = _ready_watch(conn)
    up = dbmod.set_spec(conn, w["id"], w["spec_json"], "needs_review", "x",
                        health="needs_review")
    assert up["status"] == "needs_review" and up["health_alert_kind"] == "needs_review"
    up = dbmod.set_spec(conn, w["id"], w["spec_json"], "ready")
    assert up["health_alert_kind"] == "needs_review"     # untouched when not passed



def test_health_pass_never_clears_a_marker_it_did_not_see(conn, cfg, monkeypatch):
    """Snapshot race: the scheduler marks needs_review (already emailed)
    after the monitor listed the watch as healthy — the monitor must not
    erase that marker, or the next pass emails the same episode again."""
    sent = _sent(monkeypatch)
    w = _ready_watch(conn)
    _set_watch(conn, w["id"], last_check_at=dbmod.now_iso())
    real_list = dbmod.list_watches

    def racing_list(c):
        rows = real_list(c)                  # snapshot: ready, healthy
        dbmod.set_spec(conn, w["id"], w["spec_json"], "needs_review", "refit failed",
                       health="needs_review")
        for r in rows:
            r["health_alert_kind"] = "blind_streak"   # what the snapshot believed
        return rows

    monkeypatch.setattr(dbmod, "list_watches", racing_list)
    health_pass(cfg, conn)
    monkeypatch.setattr(dbmod, "list_watches", real_list)
    assert dbmod.get_watch(conn, w["id"])["health_alert_kind"] == "needs_review"
    health_pass(cfg, conn)
    assert sent == []
