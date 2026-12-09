"""Chaos mode: inject real failures into one run so the fault handling can be watched live.

Wraps the primary provider for a single incident. Each agent task has a queue of faults that
are consumed one per model call; everything else passes through to the real model.
The orchestrator and adapter are not told which faults are coming: they must recover the same
way they would in production.
"""
from __future__ import annotations

import json
import re
import threading

import httpx

from .llm import Provider, TransientError

DEFAULT_PLAN: dict[str, list[str]] = {
    "router": ["outage", "outage", "outage"],   # primary provider down for this call -> fallback chain
    "log_analyst": ["timeout", "hallucinate"],  # one timeout -> retry; then an invented evidence line -> grounding guardrail
    "fix_proposer": ["bad_json"],               # broken JSON -> repair re-ask
}


# With no fallback provider configured, a full outage could only fail the run, so inject one
# 503 instead: the retry path recovers it.
SINGLE_PROVIDER_PLAN: dict[str, list[str]] = {**DEFAULT_PLAN, "router": ["outage"]}


class ChaosProvider:
    def __init__(self, inner: Provider, plan: dict[str, list[str]] | None = None):
        self.inner, self.name = inner, inner.name
        self.min_interval = getattr(inner, "min_interval", 0.0)
        self.plan = {k: list(v) for k, v in (plan or DEFAULT_PLAN).items()}
        self.injected: list[dict[str, str]] = []
        self.lock = threading.Lock()

    def generate(self, system: str, prompt: str, timeout: float) -> str:
        m = re.search(r"<task>(\w+)</task>", prompt)
        task = m.group(1) if m else ""
        with self.lock:
            fault = self.plan.get(task, []).pop(0) if self.plan.get(task) else None
            if fault:
                self.injected.append({"task": task, "fault": fault})
        if fault == "outage":
            raise TransientError("http 503 (chaos: primary provider outage)")
        if fault == "timeout":
            raise TransientError(f"network: {httpx.ReadTimeout.__name__} (chaos)")
        if fault == "bad_json":
            return 'Sure! Here is the plan: {"summary": "restart everything", "actions": [ (chaos: truncated reply'
        raw = self.inner.generate(system, prompt, timeout)
        if fault == "hallucinate":
            try:
                obj = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
                obj.setdefault("evidence", []).append("2026-12-09T14:02:13Z kernel: disk controller failure on /dev/sda (chaos: invented line)")
                return json.dumps(obj)
            except (ValueError, AttributeError):
                return raw
        return raw
