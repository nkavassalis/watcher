"""Minimal OpenAI-compatible chat client — stdlib urllib, no SDK.

Works against vLLM/llama.cpp/any /v1 endpoint. Token discipline lives in the
callers: onboarding is the only routine poll path that may call the LLM, and
periodic checks make ZERO calls (test_token_discipline proves it).
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

_model_cache: dict[str, str] = {}          # base_url -> resolved model id


class LLMError(Exception):
    pass


class LLMBudgetError(LLMError):
    """The model spent the whole reply budget thinking. Deterministic for a
    given prompt + budget: retrying later cannot help, raising it can."""


def _post(url: str, payload: dict, api_key: str, timeout: float, method: str = "POST") -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload).encode() if method != "GET" else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:400]
        raise LLMError(f"LLM HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LLMError(f"LLM unreachable: {e}") from e
    except json.JSONDecodeError as e:
        raise LLMError(f"LLM returned non-JSON: {e}") from e


def resolve_model(cfg: dict) -> str:
    llm = cfg["llm"]
    if llm.get("model"):
        return llm["model"]
    base = llm["base_url"].rstrip("/")
    if base in _model_cache:
        return _model_cache[base]
    data = _post(base + "/models", {}, llm.get("api_key", ""), 15, method="GET")
    try:
        model = data["data"][0]["id"]
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"no models at {base}/models") from e
    _model_cache[base] = model
    return model


def chat(cfg: dict, messages: list[dict], *, temperature: float = 0.0,
         max_tokens: int | None = None, timeout: float | None = None) -> str:
    """timeout overrides llm.timeout_seconds for this one call (the rescue
    passes its remaining wall-clock budget so the cap is real)."""
    llm = cfg["llm"]
    base = llm["base_url"].rstrip("/")
    # thinking models spend the whole budget on their chain of thought and
    # then hit the cap with an EMPTY answer (scar 2026-12-08: qwen3.8-flash-
    # next burned exactly 1200/1200 reasoning tokens on the michikake onboarding
    # and "failed cross-check" twice — deterministically, not a flake)
    budget = max_tokens or llm.get("max_tokens") or 4000
    payload = {
        "model": resolve_model(cfg),
        "messages": messages,
        "temperature": temperature,
        "max_tokens": budget,
    }
    data = _post(base + "/chat/completions", payload, llm.get("api_key", ""),
                 timeout if timeout is not None else llm.get("timeout_seconds", 300))
    try:
        choice = data["choices"][0]
        msg = choice["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"malformed chat response: {str(data)[:300]}") from e
    # reasoning-style backends leave content empty and put the reply in
    # reasoning_content (OpenAI-compat) or reasoning (vLLM parser shape);
    # chat_json extracts the JSON from whichever carried it
    text = (msg.get("content") or msg.get("reasoning_content")
            or msg.get("reasoning") or "")
    if not text.strip() and choice.get("finish_reason") == "length":
        raise LLMBudgetError(
            f"model exhausted the {budget}-token budget while thinking without "
            "answering — raise llm.max_tokens (thinking models need headroom)")
    return text


_JSON_RE = re.compile(r"\{.*\}", re.S)


def chat_json(cfg: dict, messages: list[dict], *, temperature: float = 0.0,
              max_tokens: int | None = None, timeout: float | None = None) -> dict:
    """Chat + extract the first JSON object. Raises LLMError on garbage.
    max_tokens=None defers to llm.max_tokens — do NOT reintroduce an explicit
    default here (scar 2026-12-08: a hardcoded 1200 silently overrode the
    config and starved a thinking model into an empty answer)."""
    text = chat(cfg, messages, temperature=temperature, max_tokens=max_tokens,
                timeout=timeout)
    m = _JSON_RE.search(text or "")
    if not m:
        raise LLMError(f"no JSON object in model reply: {text[:200]!r}")
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON in model reply: {e}") from e
    if not isinstance(obj, dict):
        raise LLMError("model reply JSON is not an object")
    return obj
