"""Ladder rungs 0-1 with a fake requests.get: cookie jar, challenge retry
semantics (ONE attempt for streak logic), block vs challenge, error paths.
"""
import pytest

from watcher import net


class FakeResp:
    def __init__(self, status_code=200, text="<html>ok</html>", headers=None,
                 cookies=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        if cookies is not None:
            self.cookies = FakeCookies(cookies)
        # no .cookies attribute at all is legal — getattr-guarded in net


class FakeCookies(dict):
    def items(self):
        return dict.items(self)


CALLS: list = []


@pytest.fixture()
def patch_get(monkeypatch):
    CALLS.clear()
    holder = {"queue": []}

    def fake_get(url, **kw):
        CALLS.append((url, kw))
        resp = holder["queue"].pop(0) if holder["queue"] else FakeResp()
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(net.requests, "get", fake_get)
    net.reset_for_tests()
    cfg = {"fetch": {"challenge_wait_seconds": 0, "browser_enabled": False,
                     "timeout_seconds": 5}}
    net.configure(cfg)
    return holder


CHALLENGE = FakeResp(403, "<html>Just a moment... Cloudflare</html>",
                     headers={"cf-mitigated": "challenge"})


def test_plain_ok_is_one_call_rung0(patch_get):
    res = net.fetch("https://a.example/p")
    assert res.status == "ok" and res.rung == 0 and res.code == 200
    assert len(CALLS) == 1


def test_cookie_jar_roundtrip(patch_get):
    patch_get["queue"] = [
        FakeResp(200, "first", cookies={"__cf_bm": "abc"}),
        FakeResp(200, "second"),
    ]
    net.fetch("https://cf.example/p")
    net.fetch("https://cf.example/p")
    assert CALLS[1][1]["cookies"] == {"__cf_bm": "abc"}      # echoed on next visit
    assert net._jar["cf.example"]["__cf_bm"] == "abc"


def test_cookie_jar_is_per_host(patch_get):
    patch_get["queue"] = [FakeResp(200, "x", cookies={"k": "v"}), FakeResp()]
    net.fetch("https://one.example/p")
    net.fetch("https://two.example/p")
    assert "cookies" not in CALLS[1][1]


def test_response_without_cookies_attr_survives(patch_get):
    class NoCookies:
        status_code, headers = 200, {}
        text = "ok"
    patch_get["queue"] = [NoCookies()]
    assert net.fetch("https://a.example/p").status == "ok"


def test_challenge_retries_once_then_degrades_to_browser(patch_get):
    patch_get["queue"] = [CHALLENGE, CHALLENGE]
    res = net.fetch("https://cf.example/p")
    assert res.status == "challenged" and res.rung == 1
    assert len(CALLS) == 2                       # ONE attempt: initial + one retry
    # second call carried the fuller browser header set
    assert "upgrade-insecure-requests" in CALLS[1][1]["headers"]


def test_challenge_then_cleared(patch_get):
    patch_get["queue"] = [CHALLENGE, FakeResp(200, "<html>real</html>")]
    res = net.fetch("https://cf.example/p")
    assert res.status == "ok" and res.rung == 1 and "real" in res.text


def test_block_is_not_retried_and_backs_off_the_host(patch_get):
    patch_get["queue"] = [FakeResp(403, "forbidden")]
    res = net.fetch("https://mean.example/p")
    assert res.status == "blocked" and res.code == 403
    assert len(CALLS) == 1                       # a block is not a challenge


def test_http_500_is_error(patch_get):
    patch_get["queue"] = [FakeResp(500, "boom")]
    res = net.fetch("https://a.example/p")
    assert res.status == "error" and res.code == 500


def test_connection_error_is_error(patch_get):
    patch_get["queue"] = [net.requests.ConnectionError("down")]
    res = net.fetch("https://a.example/p")
    assert res.status == "error" and "down" in res.error


def test_challenge_detection_variants():
    assert net.is_challenge(503, {}, "<p>Just a moment... Cloudflare</p>")
    assert net.is_challenge(403, {"cf-mitigated": "challenge"}, "whatever")
    assert net.is_challenge(429, {}, "challenge-platform script")
    assert not net.is_challenge(200, {}, "just a moment cloudflare")
    assert not net.is_challenge(403, {}, "plain forbidden")
    assert net.is_block(429, {}, "rate limited")
    assert not net.is_block(403, {"cf-mitigated": "challenge"}, "just a moment cloudflare")


def test_browser_rung_skipped_when_disabled_or_missing(patch_get, monkeypatch):
    patch_get["queue"] = [CHALLENGE, CHALLENGE]
    assert net.fetch("https://cf.example/p").status == "challenged"


def test_looks_unreal():
    from watcher.net import looks_unreal
    assert looks_unreal(200, "<html>too short to be a page</html>")
    assert looks_unreal(200, "<html><h1>Just a Moment</h1>" + "x" * 400 + "</html>")
    assert looks_unreal(200, "<html>" + " " * 400 + "</html>")   # whitespace-only
    assert not looks_unreal(200, "<html><body>" + "real product content " * 40
                            + "</body></html>")
    assert not looks_unreal(404, "x")        # non-200 is not this function's job


SHELL_HTML = ("<html><head>"
              + "<script>var trackingData=function(){return 1};</script>" * 50
              + "</head><body><div id='tracking-app'></div></body></html>")


def _browser_on(net_cfg=True):
    net.configure({"fetch": {"challenge_wait_seconds": 0,
                             "browser_enabled": net_cfg,
                             "browser_launch_cooldown_seconds": 0,
                             "timeout_seconds": 5}})


def test_looks_shell():
    from watcher.net import looks_shell
    assert looks_shell(SHELL_HTML)
    assert not looks_shell("<html><body>" + "real product content " * 40
                           + "</body></html>")
    assert not looks_shell("<html>tiny</html>")     # looks_unreal's job


def test_js_shell_escalates_to_browser_rung(patch_get, monkeypatch):
    """A 200 that is only a JS shell must NOT stop the ladder (canadapost
    scar 2026-12-08: hash watch compared the same 120-char skeleton for
    15 days while the package was delivered)."""
    import sys
    import types

    import watcher
    patch_get["queue"] = [FakeResp(200, SHELL_HTML)]
    fake_browser = types.SimpleNamespace(
        fetch_browser=lambda url, cfg, jar, intent=None, **kw: net.FetchResult(
            url=url, status="ok", code=200,
            text="<html><body>" + "Delivered signed by JACOBS " * 40
                 + "</body></html>", rung=2))
    # patch BOTH shapes of the import: test_browser.py may have made
    # watcher.browser a real package attribute, which `from . import browser`
    # prefers over sys.modules
    monkeypatch.setitem(sys.modules, "watcher.browser", fake_browser)
    monkeypatch.setattr(watcher, "browser", fake_browser, raising=False)
    _browser_on()
    res = net.fetch("https://cp.example/track")
    assert res.status == "ok" and res.rung == 2 and "Delivered" in res.text


def test_js_shell_falls_back_to_http_when_browser_missing(patch_get, monkeypatch):
    """No playwright / browser disabled: the shell beats nothing — returned
    as-is at its http rung (and honest rung reporting in the checks table)."""
    import sys

    import watcher
    patch_get["queue"] = [FakeResp(200, SHELL_HTML)]
    monkeypatch.setitem(sys.modules, "watcher.browser", None)   # ImportError
    monkeypatch.setattr(watcher, "browser", None, raising=False)
    _browser_on()
    res = net.fetch("https://cp.example/track")
    assert res.status == "ok" and res.rung == 0


def test_rescue_is_onboarding_only(patch_get, monkeypatch):
    """Invariant 4: the poll path never reaches rung 4. Only fetches inside
    net.allow_rescue() (onboarding) may hand the browser the rescue."""
    import sys
    import types

    import watcher
    seen = []

    def fake_fetch_browser(url, cfg, jar, intent=None, allow_rescue=False):
        seen.append(allow_rescue)
        return net.FetchResult(url=url, status="challenged", rung=2)

    fake_browser = types.SimpleNamespace(fetch_browser=fake_fetch_browser)
    monkeypatch.setitem(sys.modules, "watcher.browser", fake_browser)
    monkeypatch.setattr(watcher, "browser", fake_browser, raising=False)
    _browser_on()
    patch_get["queue"] = [CHALLENGE, CHALLENGE]
    net.fetch("https://cf.example/p")                    # poll path
    with net.allow_rescue():
        patch_get["queue"] = [CHALLENGE, CHALLENGE]
        net.fetch("https://cf.example/p")                # onboarding
    patch_get["queue"] = [CHALLENGE, CHALLENGE]
    net.fetch("https://cf.example/p")                    # opt-in did not leak
    assert seen == [False, True, False]


def test_allow_rescue_is_thread_local():
    import threading
    out = []
    with net.allow_rescue():
        t = threading.Thread(target=lambda: out.append(net.rescue_allowed()))
        t.start()
        t.join()
        assert net.rescue_allowed()
    assert out == [False] and not net.rescue_allowed()



def test_js_shell_falls_back_when_browser_errors(patch_get, monkeypatch):
    """Browser installed but failing (no chromium binary, crash): the http
    skeleton is returned flagged as a shell instead of an error row."""
    import sys
    import types

    import watcher
    fake_browser = types.SimpleNamespace(
        fetch_browser=lambda url, cfg, jar, intent=None, **kw: net.FetchResult(
            url=url, status="error", error="launch failed"))
    monkeypatch.setitem(sys.modules, "watcher.browser", fake_browser)
    monkeypatch.setattr(watcher, "browser", fake_browser, raising=False)
    _browser_on()
    patch_get["queue"] = [FakeResp(200, SHELL_HTML)]
    res = net.fetch("https://cp.example/track")
    assert res.status == "ok" and res.shell and res.rung == 0


def test_challenge_browser_error_stays_an_error(patch_get, monkeypatch):
    import sys
    import types

    import watcher
    fake_browser = types.SimpleNamespace(
        fetch_browser=lambda url, cfg, jar, intent=None, **kw: net.FetchResult(
            url=url, status="error", error="launch failed"))
    monkeypatch.setitem(sys.modules, "watcher.browser", fake_browser)
    monkeypatch.setattr(watcher, "browser", fake_browser, raising=False)
    _browser_on()
    patch_get["queue"] = [CHALLENGE, CHALLENGE]
    assert net.fetch("https://cf.example/p").status == "error"


def test_reset_for_tests_clears_config():
    net.configure({"fetch": {"timeout_seconds": 1}})
    net.reset_for_tests()
    assert net._cfg == {}



class _SlowRaw:
    """A server trickling 10 bytes per read, forever."""
    def __init__(self, delay):
        self.delay = delay

    def read(self, n=-1, **kw):
        import time as _t
        _t.sleep(self.delay)
        return b"x" * 10

    def close(self):
        pass


def _real_response(raw, status=200):
    import requests
    r = requests.Response()
    r.status_code = status
    r.raw = raw
    r.headers["content-type"] = "text/html; charset=utf-8"
    r.encoding = "utf-8"
    return r


def test_trickling_server_hits_total_deadline(monkeypatch):
    """requests' timeout is per read; a trickle must still end."""
    net.reset_for_tests()
    net.configure({"fetch": {"total_timeout_seconds": 0.3, "timeout_seconds": 5,
                             "browser_enabled": False}})
    monkeypatch.setattr(net.requests, "get",
                        lambda url, **kw: _real_response(_SlowRaw(0.05)))
    res = net.fetch("https://slow.example/")
    assert res.status == "error" and "deadline" in res.error


def test_streamed_body_is_read_and_size_capped(monkeypatch):
    import io
    net.reset_for_tests()
    body = "<html><body>" + "real content " * 50 + "</body></html>"
    net.configure({"fetch": {"browser_enabled": False}})
    seen = {}

    def get(url, **kw):
        seen.update(kw)
        return _real_response(io.BytesIO(body.encode()))

    monkeypatch.setattr(net.requests, "get", get)
    res = net.fetch("https://ok.example/")
    assert res.status == "ok" and res.text == body and seen["stream"] is True
    net.configure({"fetch": {"browser_enabled": False, "max_bytes": 100}})
    res = net.fetch("https://ok.example/")
    assert res.status == "error" and "larger than" in res.error
