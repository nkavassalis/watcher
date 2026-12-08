"""llm.chat: the budget/finish_reason contract for thinking models (scar
2026-12-08: qwen3.8-flash-next burned 1200/1200 reasoning tokens on the
michikake onboarding and returned empty content — deterministically, so the
"flaky reply" retry could never save it)."""
import pytest

from watcher import llm
from watcher.llm import LLMError


def _cfg():
    return {"llm": {"base_url": "http://x.example/v1", "model": "m",
                    "api_key": "", "timeout_seconds": 5}}


def _fake_post(monkeypatch, choice):
    def fake(url, payload, api_key, timeout, method="POST"):
        fake.payload = payload
        return {"choices": [choice], "usage": {}}
    monkeypatch.setattr(llm, "_post", fake)
    return fake


def test_chat_returns_content(monkeypatch):
    _fake_post(monkeypatch, {"message": {"content": "hello"},
                             "finish_reason": "stop"})
    assert llm.chat(_cfg(), [{"role": "user", "content": "x"}]) == "hello"


def test_chat_falls_back_to_reasoning_content(monkeypatch):
    _fake_post(monkeypatch, {"message": {"content": "",
                                         "reasoning_content": "thinking {..}"},
                             "finish_reason": "stop"})
    assert llm.chat(_cfg(), []) == "thinking {..}"


def test_chat_falls_back_to_vllm_reasoning_key(monkeypatch):
    _fake_post(monkeypatch, {"message": {"content": "", "reasoning": "{\"mode\":\"hash\"}"},
                             "finish_reason": "stop"})
    assert llm.chat(_cfg(), []) == '{"mode":"hash"}'


def test_budget_exhausted_thinking_is_a_clear_error(monkeypatch):
    """Empty answer + finish_reason=length is NOT a flake: say max_tokens."""
    _fake_post(monkeypatch, {"message": {"content": ""}, "finish_reason": "length"})
    with pytest.raises(LLMError) as e:
        llm.chat(_cfg(), [])
    assert "max_tokens" in str(e.value) and "4000" in str(e.value)


def test_budget_is_configurable(monkeypatch):
    fake = _fake_post(monkeypatch, {"message": {"content": "ok"},
                                    "finish_reason": "stop"})
    cfg = _cfg()
    cfg["llm"]["max_tokens"] = 8000
    llm.chat(cfg, [])
    assert fake.payload["max_tokens"] == 8000
    llm.chat(_cfg(), [], max_tokens=1234)
    assert fake.payload["max_tokens"] == 1234


def test_chat_json_defers_to_config_budget(monkeypatch):
    """The scar: chat_json once carried its own 1200 default that silently
    overrode llm.max_tokens and starved a thinking model every attempt."""
    fake = _fake_post(monkeypatch, {"message": {"content": '{"mode":"hash"}'},
                                    "finish_reason": "stop"})
    cfg = _cfg()
    cfg["llm"]["max_tokens"] = 8000
    llm.chat_json(cfg, [])
    assert fake.payload["max_tokens"] == 8000
