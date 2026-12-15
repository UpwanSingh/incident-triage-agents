"""One adapter for every model call.

Agents never talk to a provider directly. They call `LLM.complete_json`, which
handles timeouts, retries with backoff on rate limits and transient errors, and
JSON parsing. Provider is picked by the LLM_PROVIDER env var:

- "mock"      offline, deterministic, rule-based. For tests and keyless demos.
              The UI labels runs made with it so nothing is passed off as model output.
- "gemini"    Google Gemini REST API (GEMINI_API_KEY).
- "anthropic" Anthropic Messages API (ANTHROPIC_API_KEY).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

import httpx


class LLMError(Exception):
    """A model call failed in a way retries could not fix."""


class TransientError(LLMError):
    """Rate limit, timeout or 5xx: safe to retry. `retry_after` is the server's hint, in seconds."""

    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


def _retry_after(r: httpx.Response) -> float | None:
    h = r.headers.get("retry-after")
    if h and h.replace(".", "", 1).isdigit():
        return float(h)
    # Pollinations: "Retry after 45s"; Gemini: "retryDelay": "40s" / "Please retry in 12.3s"
    for pat in (r"[Rr]etry after (\d+(?:\.\d+)?)\s*s", r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', r"retry in (\d+(?:\.\d+)?)\s*s"):
        m = re.search(pat, r.text)
        if m:
            return float(m.group(1))
    return None


class Provider(Protocol):
    name: str

    def generate(self, system: str, prompt: str, timeout: float) -> str: ...


@dataclass
class CallRecord:
    provider: str
    attempts: int
    latency_ms: int
    error: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0


# Providers report token usage for the call that just finished on this thread.
_usage = threading.local()


def _set_usage(tokens_in: int | None, tokens_out: int | None) -> None:
    _usage.value = (int(tokens_in or 0), int(tokens_out or 0))


def _take_usage() -> tuple[int, int]:
    v = getattr(_usage, "value", (0, 0))
    _usage.value = (0, 0)
    return v


def _post(url: str, headers: dict, body: dict, timeout: float) -> dict:
    try:
        r = httpx.post(url, headers=headers, json=body, timeout=timeout)
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise TransientError(f"network: {e.__class__.__name__}") from e
    ra = _retry_after(r) if r.status_code >= 400 else None
    if r.status_code == 429 or r.status_code >= 500 or (r.status_code == 402 and ra is not None):
        raise TransientError(f"http {r.status_code} (rate limited)" if ra else f"http {r.status_code}", ra)
    if r.status_code >= 400:
        raise LLMError(f"http {r.status_code}: {r.text[:300]}")
    return r.json()


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str, name: str = "gemini"):
        self.api_key, self.model, self.name = api_key, model, name

    def generate(self, system: str, prompt: str, timeout: float) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        data = _post(url, {"x-goog-api-key": self.api_key}, body, timeout)
        try:
            u = data.get("usageMetadata", {})
            _set_usage(u.get("promptTokenCount"), (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0))
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        except (KeyError, IndexError) as e:
            raise LLMError(f"unexpected gemini response: {str(data)[:300]}") from e


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str):
        self.api_key, self.model = api_key, model

    def generate(self, system: str, prompt: str, timeout: float) -> str:
        body = {
            "model": self.model,
            "max_tokens": 1500,
            "system": system + "\nRespond with a single JSON object and nothing else.",
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        data = _post("https://api.anthropic.com/v1/messages", headers, body, timeout)
        try:
            u = data.get("usage", {})
            _set_usage(u.get("input_tokens"), u.get("output_tokens"))
            return "".join(b["text"] for b in data["content"] if b["type"] == "text")
        except (KeyError, TypeError) as e:
            raise LLMError(f"unexpected anthropic response: {str(data)[:300]}") from e


class OpenAICompatProvider:
    """Any OpenAI-style /chat/completions endpoint. Default: the free, keyless
    Pollinations endpoint (https://pollinations.ai), so the public demo runs a real model."""

    def __init__(self, base_url: str, model: str, api_key: str | None = None, name: str = "openai_compat",
                 min_interval: float = 0.0):
        self.base_url, self.model, self.api_key, self.name = base_url.rstrip("/"), model, api_key, name
        self.min_interval = min_interval  # client-side pacing for quota-limited free tiers

    def generate(self, system: str, prompt: str, timeout: float) -> str:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system + "\nRespond with a single JSON object and nothing else."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        headers = {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = _post(f"{self.base_url}/chat/completions", headers, body, timeout)
        try:
            u = data.get("usage") or {}
            _set_usage(u.get("prompt_tokens"), u.get("completion_tokens"))
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected response: {str(data)[:300]}") from e


class Throttle:
    """Spaces calls to one provider at least `interval` seconds apart, across all incidents."""

    def __init__(self, interval: float, sleep: Callable[[float], None] = time.sleep):
        self.interval, self.sleep, self.next_ok = interval, sleep, 0.0
        self.lock = threading.Lock()

    def wait(self) -> float:
        with self.lock:
            now = time.monotonic()
            delay = max(0.0, self.next_ok - now)
            self.next_ok = max(now, self.next_ok) + self.interval
        if delay:
            self.sleep(delay)
        return delay


class MockProvider:
    """Rule-based stand-in. Dispatches on the `task` tag agents put in the prompt."""

    name = "mock"

    def __init__(self, handlers: dict[str, Callable[[str], dict]] | None = None, name: str = "mock"):
        self.handlers = handlers or {}
        self.name = name
        self.fail_next: list[Exception] = []  # failure injection for tests

    def generate(self, system: str, prompt: str, timeout: float) -> str:
        if self.fail_next:
            raise self.fail_next.pop(0)
        m = re.search(r"<task>(\w+)</task>", prompt)
        task = m.group(1) if m else ""
        handler = self.handlers.get(task)
        if handler is None:
            raise LLMError(f"mock has no handler for task {task!r}")
        out = json.dumps(handler(prompt))
        _set_usage(len(system + prompt) // 4, len(out) // 4)  # rough estimate; no real model
        return out


def _extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply: tolerates code fences, prose around
    the object, and trailing extra objects or text."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise json.JSONDecodeError("no JSON object found", text, 0)


class BudgetExceeded(LLMError):
    """The per-incident cap on model calls was hit."""


@dataclass
class LLM:
    """Model client with retries, backoff, JSON repair and a provider fallback chain.

    `providers` are tried in order: if one keeps failing (after retries) the next
    one gets the call, and the switch is recorded so the trace shows it.
    """

    providers: list[Provider]
    timeout: float = 45.0
    max_attempts: int = 3
    backoff: float = 2.0
    max_wait: float = 60.0  # never honour a Retry-After longer than this
    sleep: Callable[[float], None] = time.sleep
    calls: list[CallRecord] = field(default_factory=list)
    _tl: threading.local = field(default_factory=threading.local, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def last_records(self) -> list[CallRecord]:
        """Records of the most recent complete_json call made on this thread."""
        return getattr(self._tl, "records", [])

    @property
    def provider(self) -> Provider:
        return self.providers[0]

    @property
    def name(self) -> str:
        return "+".join(p.name for p in self.providers)

    def complete_json(self, system: str, prompt: str) -> dict[str, Any]:
        self._tl.records = mine = []
        errors = []
        try:
            for provider in self.providers:
                until = _OPEN_UNTIL.get(provider.name, 0.0)
                if until > time.time():  # circuit open: its quota is spent, don't waste a call on it
                    errors.append(f"{provider.name}: skipped, quota exhausted for {int(until - time.time())}s more")
                    mine.append(CallRecord(provider.name, 0, 0, "skipped: circuit open (quota exhausted)", 0, 0))
                    continue
                try:
                    return self._with_retries(provider, system, prompt, mine)
                except LLMError as e:
                    errors.append(f"{provider.name}: {e}")
            raise LLMError("all providers failed: " + " | ".join(errors))
        finally:
            with self._lock:
                self.calls.extend(mine)

    def complete_json_on(self, name: str, system: str, prompt: str) -> dict[str, Any]:
        """One call on the named provider only (the orchestrator uses it to finish on the rule engine)."""
        provider = next(p for p in self.providers if p.name == name)
        self._tl.records = mine = []
        try:
            return self._with_retries(provider, system, prompt, mine)
        finally:
            with self._lock:
                self.calls.extend(mine)

    def has(self, name: str) -> bool:
        return any(p.name == name for p in self.providers)

    def _with_retries(self, provider: Provider, system: str, prompt: str, mine: list[CallRecord]) -> dict[str, Any]:
        last: Exception | None = None
        start = time.monotonic()
        throttle = _throttle_for(provider)
        wait = 0.0
        t_in = t_out = 0
        for attempt in range(1, self.max_attempts + 1):
            try:
                if throttle:
                    throttle.wait()
                raw = provider.generate(system, prompt, self.timeout)
                ui, uo = _take_usage()
                t_in, t_out = t_in + ui, t_out + uo
                result = _extract_json(raw)
                mine.append(CallRecord(provider.name, attempt, _ms(start), None, t_in, t_out))
                return result
            except TransientError as e:
                last = e
                if e.retry_after and e.retry_after > self.max_wait:
                    # e.g. a daily quota: waiting is pointless. Open the circuit so later calls skip this
                    # provider until the server says it is back, and fall through to the next provider now.
                    _OPEN_UNTIL[provider.name] = time.time() + e.retry_after
                    last = LLMError(f"{e} (quota exhausted, server says retry in {int(e.retry_after)}s)")
                    break
                wait = min(e.retry_after or 0.0, self.max_wait)
            except json.JSONDecodeError as e:
                last = LLMError(f"model returned invalid JSON: {e}")
                prompt += "\n\nYour last reply was not valid JSON. Reply with only the JSON object."
            except LLMError as e:  # non-retryable (4xx, bad shape)
                last = e
                break
            if attempt < self.max_attempts:
                self.sleep(max(wait, self.backoff * 2 ** (attempt - 1)))
                wait = 0.0
        mine.append(CallRecord(provider.name, attempt, _ms(start), str(last), t_in, t_out))
        raise LLMError(f"gave up after {attempt} attempt(s): {last}")


_THROTTLES: dict[int, Throttle] = {}
_OPEN_UNTIL: dict[str, float] = {}  # provider name -> epoch seconds when its circuit closes again


def _throttle_for(provider: Provider) -> Throttle | None:
    interval = getattr(provider, "min_interval", 0.0)
    if not interval:
        return None
    return _THROTTLES.setdefault(id(provider), Throttle(interval))


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _one(kind: str) -> Provider:
    kind = kind.strip().lower()
    if kind == "gemini":
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("gemini needs GEMINI_API_KEY")
        return GeminiProvider(key, os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    if kind == "gemini_backup":  # a second Gemini model: free-tier quotas are counted per model
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("gemini_backup needs GEMINI_API_KEY")
        return GeminiProvider(key, os.environ.get("GEMINI_BACKUP_MODEL", "gemini-3.5-flash"), name="gemini-backup")
    if kind == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("anthropic needs ANTHROPIC_API_KEY")
        return AnthropicProvider(key, os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5"))
    if kind == "pollinations":
        key = os.environ.get("POLLINATIONS_API_KEY")
        # anonymous tier allows about 1 reply per 45 s per IP; pace calls to fit
        return OpenAICompatProvider("https://text.pollinations.ai/openai",
                                    os.environ.get("POLLINATIONS_MODEL", "openai"), key, name="pollinations",
                                    min_interval=0.0 if key else float(os.environ.get("POLLINATIONS_INTERVAL", "46")))
    if kind == "openai_compat":
        return OpenAICompatProvider(os.environ["OPENAI_COMPAT_BASE_URL"], os.environ["OPENAI_COMPAT_MODEL"],
                                    os.environ.get("OPENAI_COMPAT_API_KEY"))
    if kind in ("mock", "rules"):
        from .agents.mock_rules import MOCK_HANDLERS

        return MockProvider(MOCK_HANDLERS, name=kind)
    raise RuntimeError(f"unknown provider {kind!r}")


def providers_from_env() -> list[Provider]:
    """LLM_PROVIDERS is a comma-separated fallback chain, e.g. "gemini,pollinations"."""
    spec = os.environ.get("LLM_PROVIDERS") or os.environ.get("LLM_PROVIDER") or "mock"
    kinds = [k.strip().lower() for k in spec.split(",")]
    # Free-tier quotas are per model, so "gemini" brings a second Gemini model right behind it
    # unless the chain already names gemini_backup or GEMINI_BACKUP_MODEL=none.
    if "gemini" in kinds and "gemini_backup" not in kinds and os.environ.get("GEMINI_BACKUP_MODEL", "").lower() != "none":
        kinds.insert(kinds.index("gemini") + 1, "gemini_backup")
    # Graceful degradation: if every model is out of quota, finish the run on the deterministic rule engine
    # (clearly labelled "rules") instead of failing. It goes before any anonymous, throttled provider, which at
    # ~1 reply per 45 s cannot finish an 8-call pipeline inside the incident deadline anyway.
    if os.environ.get("DEGRADE_TO_RULES", "1") != "0" and "mock" not in kinds and any(k not in ("mock", "") for k in kinds):
        throttled = [i for i, k in enumerate(kinds) if k == "pollinations" and not os.environ.get("POLLINATIONS_API_KEY")]
        kinds.insert(throttled[0] if throttled else len(kinds), "rules")
    providers = []
    for k in kinds:
        if not k.strip():
            continue
        try:
            providers.append(_one(k))
        except (RuntimeError, KeyError) as e:  # missing key: skip it, keep the rest of the chain
            print(f"[llm] skipping provider {k.strip()!r}: {e}", flush=True)
    return providers or [_one("mock")]


def open_circuits() -> dict[str, int]:
    """Providers this process is skipping because their quota is spent, with seconds until it is tried again."""
    now = time.time()
    return {name: int(until - now) for name, until in _OPEN_UNTIL.items() if until > now}
