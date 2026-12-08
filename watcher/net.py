"""The one outbound path + the bot-check ladder (see the bot-check-ladder skill).

Rung 0  per-host cookie jar — the fix that actually matters for Cloudflare.
Rung 1  one delayed retry with fuller browser headers on a challenge.
Rung 2  persistent-context headless Chromium (browser.py), per-host cooldown.
Rung 3  rules-based modal dismissal (browser.py, no model).
Rung 4  LLM rescue, hard action allowlist (browser.py, gated).

`requests.get` stays the seam: tests monkeypatch it and fake responses need
only .status_code/.headers/.text and optionally .cookies. Retry/fallback
knobs are OFF until configure() runs, so the hermetic suite keeps
single-request semantics.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

from .textutil import html_to_text

# challenge vs ban: a challenge is a machine problem (wait + browser headers);
# 403/429 without a challenge signature is a block -> host backoff.
BLOCK_STATUSES = (403, 429)

_jar: dict[str, dict[str, str]] = {}          # host -> {name: value}
_last_browser_launch: dict[str, float] = {}   # host -> monotonic of last rung-2 launch

# knobs live here but stay inert until configure(cfg) — see module docstring
_cfg: dict = {}


_local = threading.local()                    # per-thread: rung-4 rescue opt-in


@contextmanager
def allow_rescue():
    """Enable rung 4 (the LLM rescue) for fetches inside this block, on this
    thread only. Onboarding opts in; the poll path never does, so a challenged
    poll costs zero LLM calls (invariant 4). Thread-local because the web
    thread (check-now) and the scheduler thread fetch concurrently."""
    prev = getattr(_local, "rescue", False)
    _local.rescue = True
    try:
        yield
    finally:
        _local.rescue = prev


def rescue_allowed() -> bool:
    return getattr(_local, "rescue", False)


def configure(cfg: dict) -> None:
    """cfg is the whole app config; fetch/browser read from it."""
    global _cfg
    _cfg = cfg


def reset_for_tests() -> None:
    global _cfg
    _jar.clear()
    _last_browser_launch.clear()
    _cfg = {}


def host_of(url: str) -> str:
    return (urlparse(url).netloc or "?").lower()


@dataclass
class FetchResult:
    url: str
    status: str = "error"          # ok|challenged|blocked|error
    code: int | None = None
    text: str = ""                 # raw HTML when ok
    rung: int | None = None
    error: str | None = None
    headers: dict = field(default_factory=dict)
    shell: bool = False            # ok result that is a JS skeleton (see looks_shell)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# ---- rung 0: cookie jar -------------------------------------------------------

def _cookies_for(host: str) -> dict:
    return dict(_jar.get(host, {}))


def _store_cookies(host: str, resp) -> None:
    cookies = getattr(resp, "cookies", None)
    if not cookies:
        return
    try:
        items = cookies.items() if hasattr(cookies, "items") else resp.cookies.get_dict().items()
    except Exception:
        return
    if items:
        _jar.setdefault(host, {}).update(dict(items))


def _headers(extra: dict | None = None) -> dict:
    h = {
        "user-agent": _cfg.get("fetch", {}).get(
            "user_agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-CA,en;q=0.9",
    }
    h.update(extra or {})
    return h


def _read_body(resp, deadline: float, max_bytes: int) -> None:
    """Download a streamed body against a TOTAL wall-clock deadline. requests'
    timeout bounds each socket read, so a server trickling a byte every few
    seconds could hold the scheduler thread forever. Fakes in tests are not
    requests.Response objects and skip this (their .text is already there)."""
    if not isinstance(resp, requests.Response):
        return
    chunks, size = [], 0
    try:
        for chunk in resp.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if time.monotonic() > deadline:
                raise requests.Timeout("page download exceeded the total deadline")
            if size > max_bytes:
                raise requests.RequestException(f"page larger than {max_bytes} bytes")
    finally:
        resp.close()
    resp._content = b"".join(chunks)      # .text/.content now read from memory
    resp._content_consumed = True


def _http_get(url: str, headers: dict, timeout: float):
    """One requests.get with the host's cookies attached (the seam for tests)."""
    host = host_of(url)
    fcfg = _cfg.get("fetch", {})
    deadline = time.monotonic() + fcfg.get("total_timeout_seconds", 60)
    kw: dict = {"headers": headers, "timeout": timeout, "allow_redirects": True,
                "stream": True}
    ck = _cookies_for(host)
    if ck:
        kw["cookies"] = ck
    resp = requests.get(url, **kw)
    _read_body(resp, deadline, fcfg.get("max_bytes", 10_000_000))
    _store_cookies(host, resp)
    return resp


# ---- challenge / block detection ------------------------------------------------

def is_challenge(code: int, headers, body: str) -> bool:
    headers = headers or {}
    try:
        get = headers.get
    except AttributeError:
        return False
    if code in (403, 503) and str(get("cf-mitigated", "")).lower() == "challenge":
        return True
    if code not in (403, 503, 429):
        return False
    head = (body or "")[:4096].lower()
    return ("just a moment" in head and "cloudflare" in head) or "challenge-platform" in head


def is_block(code: int, headers, body: str) -> bool:
    return code in BLOCK_STATUSES and not is_challenge(code, headers, body)


# HTTP 200s that are really an outage or a soft bot wall: error pages and
# interstitials served with a success code. Used ONLY to suppress staleness
# verdicts and to refuse re-fitting — never on the trigger path — so the
# signature list is deliberately biased toward MISSING staleness, never
# firing a re-fit because a real page happened to mention "rate limit".
OUTAGE_SIGNATURES = (
    "just a moment", "attention required", "enable javascript and cookies",
    "service unavailable", "bad gateway", "gateway timeout", "too many requests",
    "rate limit", "access denied", "are you a robot", "temporarily unavailable",
    "server error", "checking your browser", "verify you are a human",
)


def looks_unreal(code: int, body: str) -> bool:
    """A 200 that is not really the page: too short to be a page, or carrying
    an outage/bot-wall signature in its head."""
    if code != 200:
        return False
    text = body or ""
    if len("".join(text.split())) < 300:   # all-whitespace padding counts as empty
        return True
    head = text[:4096].lower()
    return any(s in head for s in OUTAGE_SIGNATURES)


def looks_shell(html: str) -> bool:
    """A 200 whose HTML is substantial but whose VISIBLE text is ~nothing: a
    JavaScript-rendered shell whose real content arrives via XHR after load.
    For our purposes that is a failed fetch — accepting it as success made a
    hash watch compare the same 120-char skeleton hourly for 15 days while a
    Canada Post package moved and got delivered (scar 2026-12-08). The ladder
    escalates these to the browser rungs instead of stopping at the 200."""
    text = html or ""
    if len(text) < 1000:
        return False        # tiny HTML is looks_unreal's job, not this one
    return len("".join(html_to_text(text).split())) < 300


FULL_BROWSER_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "accept-language": "en-CA,en;q=0.9",
    "accept-encoding": "gzip, deflate, br",
    "upgrade-insecure-requests": "1",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
}


# ---- rungs 0-1: stateless HTTP ---------------------------------------------------

def fetch_http(url: str) -> tuple[FetchResult, bool]:
    """Returns (result, needs_browser). needs_browser=True means still challenged."""
    fcfg = _cfg.get("fetch", {})
    timeout = fcfg.get("timeout_seconds", 25)
    rung = 0
    try:
        resp = _http_get(url, _headers(), timeout)
    except requests.RequestException as e:
        return FetchResult(url=url, status="error", error=f"fetch failed: {e}"), False

    if is_challenge(resp.status_code, resp.headers, resp.text):
        # rung 1: wait once, retry once with fuller headers. A still-challenged
        # response is returned as-is so the caller counts ONE attempt.
        wait = fcfg.get("challenge_wait_seconds", 20)
        if wait:
            time.sleep(wait)
        try:
            resp = _http_get(url, _headers(FULL_BROWSER_HEADERS), timeout)
        except requests.RequestException as e:
            return FetchResult(url=url, status="error", error=f"fetch failed: {e}"), True
        if is_challenge(resp.status_code, resp.headers, resp.text):
            return (FetchResult(url=url, status="challenged", code=resp.status_code,
                                text=resp.text, rung=1), True)
        if is_block(resp.status_code, resp.headers, resp.text):
            return FetchResult(url=url, status="blocked", code=resp.status_code,
                               text=resp.text, rung=1), False
        rung = 1

    if is_block(resp.status_code, resp.headers, resp.text):
        return FetchResult(url=url, status="blocked", code=resp.status_code,
                           text=resp.text, rung=rung), False
    if resp.status_code >= 400:
        return FetchResult(url=url, status="error", code=resp.status_code,
                           error=f"HTTP {resp.status_code}", rung=rung), False

    ok_result = FetchResult(url=url, status="ok", code=resp.status_code,
                            text=resp.text, rung=rung,
                            headers=dict(resp.headers or {}),
                            shell=looks_shell(resp.text))
    if looks_shell(resp.text):
        # a 200 that is only a JS shell is a failure for watching purposes:
        # climb on (the browser rung renders the XHR-filled DOM); callers get
        # this result as the fallback when the browser is unavailable
        return ok_result, True
    return ok_result, False


# ---- the ladder --------------------------------------------------------------------

def fetch(url: str) -> FetchResult:
    """Climb the ladder for one URL. Never raises; callers get a FetchResult."""
    result, needs_browser = fetch_http(url)
    if not needs_browser:
        return result

    fcfg = _cfg.get("fetch", {})
    if not fcfg.get("browser_enabled", True):
        return result
    try:
        from . import browser  # playwright is an optional runtime dep
    except ImportError:
        return result
    if getattr(browser, "fetch_browser", None) is None:
        return result                      # module present but not usable

    host = host_of(url)
    cooldown = fcfg.get("browser_launch_cooldown_seconds", 600)
    now = time.monotonic()
    if now - _last_browser_launch.get(host, -1e9) < cooldown:
        return result                      # rung-2 cooldown: a stuck site can't fork a browser per second
    _last_browser_launch[host] = now
    rendered = browser.fetch_browser(url, _cfg, _jar, allow_rescue=rescue_allowed())
    if not rendered.ok and result.ok:
        # the browser failed on a JS shell: the http skeleton (flagged shell)
        # still beats an error row — the health watchdog speaks up about it
        return result
    return rendered
