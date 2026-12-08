"""In-process scheduler thread: onboards pending watches, polls due ones.

One connection per thread (house invariant 3): the thread opens its own via
db.connect(db.path_of(...)) and never shares the request connection. Config is
re-read from the live dict each tick so settings edits apply without restart.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager

from . import db, evaluate, net, notify, onboard

log = logging.getLogger("watcher.scheduler")

ERROR_RETRY_CAP_MINUTES = 60          # an errored check retries within the hour at most
REFIT_COOLDOWN_HOURS = 24             # stale twice within a day -> human, not LLM
BLIND_STREAK_N = 5                    # consecutive not-seeing checks -> alert
NOT_CHECKED_GRACE_HOURS = 2           # slack on top of 2x interval before alerting
ONBOARD_PER_TICK = 1                  # one LLM onboarding per tick: polls never starve
STRIKE_GAP_CAP_MINUTES = 60           # 2nd blind strike must come >= min(interval, this) later

# One check of a given watch at a time, process-wide: the web thread's
# check-now and the scheduler thread both call check_once. Without this, two
# concurrent checks both saw "not yet changed" and both emailed.
_watch_locks: dict[int, threading.Lock] = {}
_watch_locks_guard = threading.Lock()


@contextmanager
def _watch_lock(watch_id: int):
    with _watch_locks_guard:
        lock = _watch_locks.setdefault(watch_id, threading.Lock())
    with lock:
        yield


def _refit_email(cfg: dict, watch: dict, ok: bool, reason: str) -> None:
    """Operational alert, independent of the per-watch notify_email toggle.
    Never raises: a dead mailbox must not derail the scheduler."""
    try:
        mid = notify.notify_refit(cfg, watch, ok, reason)
        if mid:
            log.info("refit alert (%s) emailed for watch %s: %s",
                     "ok" if ok else "fail", watch["id"], mid)
    except notify.NotifyError as e:
        log.warning("refit alert email failed for watch %s: %s", watch["id"], e)


def _begin_refit(cfg: dict, conn, watch: dict, rung: int | None = None) -> dict:
    """Second consecutive blind poll of a REAL page: the detector is unfit.
    Queue an auto re-fit (old spec kept until the new one validates) — unless
    we just re-fit inside the cooldown, which means the LLM already tried and
    the page is beyond automatic help."""
    last = watch.get("auto_refit_at")
    if last and last > db.iso_minus(REFIT_COOLDOWN_HOURS):
        db.record_check(conn, watch["id"], "stale", rung=rung, shell=0,
                        detail=f"blind again within {REFIT_COOLDOWN_HOURS}h of the "
                               "last auto-refit; needs review")
        updated = db.set_spec(conn, watch["id"], watch["spec_json"], "needs_review",
                              "detector keeps going blind after auto-refit",
                              health="needs_review")        # this email is the alert
        _refit_email(cfg, watch, False,
                     f"the detector went blind again within {REFIT_COOLDOWN_HOURS} "
                     "hours of the last auto-refit — the automatic re-fit is not "
                     "keeping up; review the watch in the UI")
        return updated
    db.record_check(conn, watch["id"], "stale", rung=rung, shell=0,
                    detail="detector blind — no needle found on two consecutive "
                           "polls; auto-refit queued")
    db.mark_refitting(conn, watch["id"])
    return db.get_watch(conn, watch["id"])


# ---- watch health: every state in which a watch cannot possibly fire speaks up
# exactly once. Deterministic, LLM-free, edge-triggered per episode: an ailment
# emails once and stays quiet until the watch recovers and falls ill again.

def _health_ailment(conn, w: dict, now: str) -> tuple[str, str] | None:
    if w["status"] == "needs_review":
        return ("needs_review",
                w.get("onboard_error")
                or "onboarding or re-fit did not produce a usable detector")
    if w["status"] == "refitting":
        # retries legitimately keep a re-fit open for hours (onboard backoff);
        # the alarm is an attempt that is OVERDUE, i.e. nobody is running it
        due = w["next_check_at"]
        if due and due < db.iso_minus(NOT_CHECKED_GRACE_HOURS):
            return ("not_checked",
                    f"an auto re-fit attempt has been overdue for over "
                    f"{NOT_CHECKED_GRACE_HOURS}h — is the scheduler running? "
                    "check the server log")
        return None
    if w["status"] != "ready":
        return None                       # pending: user just added it; paused: their call
    recent = db.recent_check_statuses(conn, w["id"], BLIND_STREAK_N)
    if len(recent) == BLIND_STREAK_N and all(
            s in ("challenged", "blocked", "error", "unreal") for s in recent):
        return ("blind_streak",
                f"the last {BLIND_STREAK_N} checks were all challenged/blocked/"
                "error/unreal — Watcher is not seeing this page at all")
    if w.get("last_shell"):
        return ("shell_only",
                "the page is JavaScript-rendered and the rendering browser is "
                "unavailable (disabled, missing, or in cooldown) — Watcher is "
                "comparing an empty skeleton")
    grace_hours = (2 * w["interval_minutes"] / 60) + NOT_CHECKED_GRACE_HOURS
    stale_before = db.iso_minus(grace_hours)
    host = db._host_of(w["url"])
    if w["last_check_at"]:
        if (w["last_check_at"] < stale_before
                and not db.host_blocked(conn, host, now)):
            return ("not_checked",
                    f"last check was {w['last_check_at']} — over {grace_hours:.0f}h "
                    "ago for an interval the user set to "
                    f"{w['interval_minutes']} min; check the server log")
    elif w["updated_at"] and w["updated_at"] < stale_before \
            and not db.host_blocked(conn, host, now):
        return ("not_checked", "this watch has never completed a scheduled check")
    return None


def health_pass(cfg: dict, conn) -> None:
    for w in db.list_watches(conn):
        if w["status"] == "paused":
            continue
        ailment = _health_ailment(conn, w, db.now_iso())
        if ailment is None:
            if w["health_alert_kind"]:
                db.mark_health(conn, w["id"], None,       # recovered: re-arm
                               expect=w["health_alert_kind"])
            continue
        kind, reason = ailment
        if w["health_alert_kind"] == kind:
            continue                                      # this episode already told
        if not db.mark_health(conn, w["id"], kind, expect=w["health_alert_kind"]):
            continue                                      # changed under us: next pass decides
        try:
            notify.notify_health(cfg, w, kind, reason)
        except notify.NotifyError as e:
            log.warning("health alert email failed for watch %s: %s",
                        w["id"], e)


def check_once(cfg: dict, conn, watch: dict) -> dict:
    """Run one poll of one watch. THE decision point for pending-vs-error —
    never fork this logic. Returns the updated watch row.

    Serialized per watch (_watch_lock) and run against a FRESH row read under
    the lock: a concurrent check may have just changed its state (emailed,
    queued a re-fit, been paused or deleted)."""
    with _watch_lock(watch["id"]):
        fresh = db.get_watch(conn, watch["id"])
        if fresh is None or fresh["status"] != "ready":
            return fresh                  # deleted / paused / re-fitting meanwhile
        return _check_once_locked(cfg, conn, fresh)


def _check_once_locked(cfg: dict, conn, watch: dict) -> dict:
    result = net.fetch(watch["url"])
    host = db._host_of(watch["url"])

    if result.status == "blocked":
        delay = db.note_host_block(conn, host,
                                   cfg["fetch"]["block_backoff_base_seconds"],
                                   cfg["fetch"]["block_backoff_max_seconds"])
        detail = f"blocked (HTTP {result.code}); host paused {delay}s"
        db.record_check(conn, watch["id"], "blocked", rung=result.rung, detail=detail,
                        shell=0)
        db.schedule_next(conn, watch["id"], watch["interval_minutes"])
        return db.get_watch(conn, watch["id"])

    if result.status == "challenged":
        # a challenge is not a ban: waiting IS the retry, so keep the user interval
        db.record_check(conn, watch["id"], "challenged", rung=result.rung,
                        detail="bot check not cleared; will try again next cycle")
        db.schedule_next(conn, watch["id"], watch["interval_minutes"])
        return db.get_watch(conn, watch["id"])

    if not result.ok:
        db.record_check(conn, watch["id"], "error", rung=result.rung,
                        detail=result.error or "fetch failed")
        db.schedule_next(conn, watch["id"],
                         min(watch["interval_minutes"], ERROR_RETRY_CAP_MINUTES))
        return db.get_watch(conn, watch["id"])

    db.clear_host_block(conn, host)
    try:
        spec = json.loads(watch["spec_json"]) if watch["spec_json"] else None
    except json.JSONDecodeError:
        spec = None
    if not isinstance(spec, dict) or evaluate.validate_spec(spec):
        db.record_check(conn, watch["id"], "error", rung=result.rung,
                        detail="stored spec is invalid; re-onboard needed")
        return db.set_spec(conn, watch["id"], None, "needs_review",
                           "stored spec is invalid")

    shell = int(result.shell)
    if spec["mode"] == "hash" and (result.shell or net.looks_unreal(result.code,
                                                                    result.text)):
        # a hash watch diffs whatever it is given: an outage interstitial, a
        # soft bot wall or a JS skeleton (browser in cooldown) would read as
        # "page changed" — and again when the real page comes back. Not a
        # page: no verdict, baseline untouched. blind_streak/shell_only speak
        # up if it never stops.
        why = ("page is a JavaScript skeleton and the rendering browser is "
               "unavailable" if result.shell else
               "page looks like an outage/bot-wall (HTTP 200 interstitial)")
        db.record_check(conn, watch["id"], "unreal", rung=result.rung,
                        detail=why + "; not compared against the baseline",
                        shell=shell)
        db.schedule_next(conn, watch["id"], watch["interval_minutes"])
        return db.get_watch(conn, watch["id"])

    ev = evaluate.evaluate(spec, result.text, watch.get("baseline_hash"))
    detail = ev["detail"]

    # --- detector fitness: two-strike staleness --------------------------------
    # A condition spec with absent needles that finds NEITHER signal on the
    # page is blind (the site redesigned around it). One blind poll of a real
    # page is only a 'suspect' check row; a second consecutive one queues an
    # auto re-fit. Pages that look like an outage or a soft bot wall (200
    # interstitial) are recorded as 'unreal' and never count — an outage must
    # not burn the detector or fire an LLM call.
    if ev["status"] == "ok" and ev.get("blind"):
        # a JS skeleton (browser rung unavailable) is not the page either:
        # fitting a new detector to it would be fitting to nothing
        if result.shell or net.looks_unreal(result.code, result.text):
            why = ("page is a JavaScript skeleton and the rendering browser is "
                   "unavailable" if result.shell else
                   "page looks like an outage/bot-wall (HTTP 200 interstitial)")
            db.record_check(conn, watch["id"], "unreal", rung=result.rung,
                            detail=why + "; not counted against the detector",
                            shell=shell)
            db.schedule_next(conn, watch["id"], watch["interval_minutes"])
            return db.get_watch(conn, watch["id"])
        # two strikes = two observations: the second only counts once the
        # first sighting is at least one poll interval old (capped at 1h)
        first = db.suspect_streak_start(conn, watch["id"])
        gap_h = min(watch["interval_minutes"], STRIKE_GAP_CAP_MINUTES) / 60
        if first and first <= db.iso_minus(gap_h):
            return _begin_refit(cfg, conn, watch, rung=result.rung)
        db.record_check(conn, watch["id"], "suspect", rung=result.rung,
                        detail=("no detector needle found on the page (1/2); one "
                                "more blind poll re-fits the detector") if not first
                        else ("still blind (1/2) — too soon after the first blind "
                              "poll to count as a second strike"),
                        matched=json.dumps(ev["matched"]) if ev["matched"] else None,
                        snapshot_hash=ev["snapshot_hash"], shell=shell)
        db.schedule_next(conn, watch["id"], watch["interval_minutes"])
        return db.get_watch(conn, watch["id"])

    # edge-triggered email: condition specs fire once per transition into
    # "changed"; hash specs fire on every real change. The edge is measured
    # against the last check that evaluated the page (db.last_verdict), NOT
    # watches.last_status — an intervening error/challenge/outage row would
    # otherwise re-arm the trigger and re-send the same alert.
    if (ev["status"] == "changed" and watch["notify_email"]
            and (spec["mode"] == "hash"
                 or db.last_verdict(conn, watch["id"]) != "changed")):
        try:
            mid = notify.notify_change(cfg, watch, detail)
            if mid:
                detail += f"; emailed {cfg['email']['to']} ({mid})"
        except notify.NotifyError as e:
            detail += f"; EMAIL FAILED: {e}"
            log.warning("notify failed for watch %s: %s", watch["id"], e)

    db.record_check(
        conn, watch["id"], ev["status"], rung=result.rung, detail=detail,
        matched=json.dumps(ev["matched"]) if ev["matched"] else None,
        snapshot_hash=ev["snapshot_hash"], baseline_hash=ev["baseline_hash"],
        shell=shell)
    db.schedule_next(conn, watch["id"], watch["interval_minutes"])
    return db.get_watch(conn, watch["id"])


class Scheduler(threading.Thread):
    """Daemon loop. stop() is graceful; exceptions never kill the thread.

    Exposes a heartbeat (tick_started / last_tick_done, monotonic seconds) so
    the separate HealthMonitor thread can tell when a tick has hung — the
    watchdog no longer lives inside the loop it is supposed to watch."""

    def __init__(self, get_cfg, db_path: str, tick_seconds: float | None = None):
        super().__init__(daemon=True, name="watcher-scheduler")
        self._get_cfg = get_cfg
        self._db_path = db_path
        self._tick = tick_seconds
        self._stop = threading.Event()
        self._ticks = 0
        self.tick_started: float | None = None
        self.last_tick_done: float | None = None

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def run(self) -> None:
        while not self._stop.is_set():
            self.tick_started = time.monotonic()
            try:
                self.tick_once()
            except Exception:
                log.exception("scheduler tick failed")
            finally:
                self.tick_started = None
                self.last_tick_done = time.monotonic()
            tick = self._tick or self._get_cfg()["scheduler"]["tick_seconds"]
            self._stop.wait(max(1, tick))
        log.info("scheduler stopped")

    def tick_once(self) -> None:
        cfg = self._get_cfg()
        net.configure(cfg)
        conn = db.connect(self._db_path)
        try:
            # polls first: a slow onboarding (LLM minutes) must never delay
            # the due checks of every other watch
            now = db.now_iso()
            for w in db.due_watches(conn, now):
                # the due list was built before the loop: an earlier watch on
                # the same host may have just been blocked — honour it now
                if db.host_blocked(conn, db._host_of(w["url"]), db.now_iso()):
                    continue
                try:
                    check_once(cfg, conn, w)
                except Exception:
                    log.exception("check failed for watch %s", w["id"])
                    db.record_check(conn, w["id"], "error", detail="check crashed")
                    db.schedule_next(conn, w["id"],
                                     min(w["interval_minutes"], ERROR_RETRY_CAP_MINUTES))
            for w in db.pending_onboarding(conn)[:ONBOARD_PER_TICK]:
                try:
                    updated = onboard.onboard(cfg, conn, w)
                    if updated and updated["status"] == "ready":
                        db.schedule_next(conn, w["id"], w["interval_minutes"])
                except Exception:
                    log.exception("onboarding failed for watch %s", w["id"])
                    if w["status"] == "refitting":
                        # an auto re-fit crashed: keep the old spec, alert,
                        # and hand it to a human — never silently drop back
                        db.set_spec(conn, w["id"], w["spec_json"], "needs_review",
                                    "auto-refit crashed",
                                    health="needs_review")  # this email is the alert
                        _refit_email(cfg, w, False,
                                     "the automatic re-fit crashed (see server log); "
                                     "the old detector was kept and the watch is "
                                     "paused for review")
                    else:
                        db.set_spec(conn, w["id"], None, "needs_review",
                                    "onboarding crashed")
            self._ticks += 1
            if self._ticks % 100 == 1:
                db.prune_checks(conn)
        finally:
            conn.close()


class HealthMonitor(threading.Thread):
    """The watchdog, on its own thread with its own connection: runs
    health_pass and watches the scheduler's heartbeat. It used to run at the
    end of the scheduler tick, so a hung tick (a stuck fetch, LLM, browser)
    silenced exactly the alarms meant to report it."""

    def __init__(self, get_cfg, db_path: str, scheduler: Scheduler | None,
                 interval_seconds: float = 60):
        super().__init__(daemon=True, name="watcher-health")
        self._get_cfg = get_cfg
        self._db_path = db_path
        self._sched = scheduler
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._stall_alerted = False

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception:
                log.exception("health monitor tick failed")
            self._stop.wait(max(1, self._interval))

    def scheduler_ailment(self, cfg: dict) -> str | None:
        s = self._sched
        if s is None:
            return None
        if not s.is_alive() and not s.stopped:
            return "the scheduler thread has died — no watch is being checked"
        started = s.tick_started
        limit = cfg["scheduler"].get("stall_minutes", 45) * 60
        if started is not None and time.monotonic() - started > limit:
            return (f"a scheduler tick has been running for "
                    f"{(time.monotonic() - started) / 60:.0f} min — something is "
                    "hung (fetch, browser or LLM); no watch is being checked")
        return None

    def tick_once(self) -> None:
        cfg = self._get_cfg()
        conn = db.connect(self._db_path)
        try:
            health_pass(cfg, conn)
        finally:
            conn.close()
        ailment = self.scheduler_ailment(cfg)
        if ailment is None:
            self._stall_alerted = False                  # recovered: re-arm
        elif not self._stall_alerted:
            self._stall_alerted = True
            log.error("scheduler unhealthy: %s", ailment)
            try:
                notify.notify_scheduler(cfg, ailment)
            except notify.NotifyError as e:
                log.warning("scheduler stall email failed: %s", e)
