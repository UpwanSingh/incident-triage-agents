"""Evidence package: a deterministic summary of the incident input, built before any model runs.

Simple harnesses that hand the model a well-structured evidence package outdiagnose elaborate agent
pipelines (Bi & Zhang, arXiv 2610.35767). This module does the structuring in plain code, so it costs
nothing and cannot hallucinate: counts by level and service, the time window, the first error,
change events (deploys, config, scaling), repeated messages, HTTP statuses and exception types.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?")
LEVEL = re.compile(r"\blevel[=:]\s*\"?(\w+)|\b(FATAL|ERROR|WARN(?:ING)?|INFO|DEBUG)\b", re.I)
SERVICE = re.compile(r"\b(?:service|svc|app|container|pod)[=:]\s*\"?([\w.-]+)", re.I)
CHANGE = re.compile(r"deploy|rolled out|rollout|release|config(?:map)? (?:change|update|reload)|feature flag|"
                    r"migrat|scal(?:ed|ing)|replicas|upgrade|restart", re.I)
HTTP = re.compile(r"\b(?:HTTP/\d\.\d\"?\s|status[=:]\s*|\b(?:GET|POST|PUT|DELETE|PATCH) \S+ )([1-5]\d\d)\b")
EXC = re.compile(r"\b([A-Z][\w.]*(?:Error|Exception|Exhausted|Timeout|Killed))\b|\b(OOMKilled|SIGKILL|SIGSEGV|panic)\b")
ERRORISH = re.compile(r"\b(error|fatal|panic|exception|critical|crit|5\d\d|killed|refused|timed? ?out)\b", re.I)
_LEVELS = {"warning": "warn", "crit": "fatal", "critical": "fatal", "err": "error"}


def _norm(line: str) -> str:
    t = TS.sub("", line)
    t = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", t)
    t = re.sub(r"\d+", "#", t)
    return " ".join(t.split())[:160]


def build_digest(text: str, max_items: int = 5) -> dict[str, Any]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    levels: Counter[str] = Counter()
    services: Counter[str] = Counter()
    error_services: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    exceptions: Counter[str] = Counter()
    messages: Counter[str] = Counter()
    changes: list[str] = []
    first_error = None
    stamps = []
    for ln in lines:
        m = TS.search(ln)
        if m:
            stamps.append(m.group(0))
        lv = LEVEL.search(ln)
        level = (lv.group(1) or lv.group(2)).lower() if lv else ("error" if ERRORISH.search(ln) else "other")
        level = _LEVELS.get(level, level)
        levels[level] += 1
        s = SERVICE.search(ln)
        if s:
            services[s.group(1)] += 1
        is_err = level in ("error", "fatal") or (level == "other" and bool(ERRORISH.search(ln)))
        if is_err:
            if s:
                error_services[s.group(1)] += 1
            if first_error is None:
                first_error = ln.strip()
        if CHANGE.search(ln) and len(changes) < max_items:
            changes.append(ln.strip())
        for code in HTTP.findall(ln):
            statuses[code] += 1
        for a, b in EXC.findall(ln):
            exceptions[a or b] += 1
        messages[_norm(ln)] += 1
    repeated = [{"pattern": p, "count": c} for p, c in messages.most_common(max_items) if c > 1]
    return {
        "lines": len(lines),
        "window": {"first": min(stamps), "last": max(stamps)} if stamps else None,
        "levels": dict(levels.most_common()),
        "services": dict(services.most_common(max_items)),
        "error_services": dict(error_services.most_common(max_items)),
        "first_error": first_error,
        "change_events": changes,
        "http_status": dict(statuses.most_common(max_items)),
        "exceptions": dict(exceptions.most_common(max_items)),
        "repeated": repeated,
    }


def render(d: dict[str, Any]) -> str:
    """Compact text form for prompts."""
    out = [f"lines: {d['lines']}"]
    if d["window"]:
        out.append(f"time window: {d['window']['first']} .. {d['window']['last']}")
    for key in ("levels", "services", "error_services", "http_status", "exceptions"):
        if d[key]:
            out.append(f"{key}: " + ", ".join(f"{k}={v}" for k, v in d[key].items()))
    if d["first_error"]:
        out.append(f"first error line: {d['first_error']}")
    if d["change_events"]:
        out.append("change events (deploys, config, scaling):\n" + "\n".join(f"  {c}" for c in d["change_events"]))
    if d["repeated"]:
        out.append("repeated messages:\n" + "\n".join(f"  x{r['count']}  {r['pattern']}" for r in d["repeated"]))
    return "\n".join(out)
