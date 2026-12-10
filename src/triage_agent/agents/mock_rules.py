"""Deterministic handlers used by MockProvider. Keyword rules, not a model.

They let the whole pipeline run offline (tests, keyless demo). Runs made with them
are labeled 'mock' in the UI and API.
"""
from __future__ import annotations

import json
import re

RULES = [
    # (pattern, kind, error_type, severity, cause)
    (r"too many connections|connection pool|pool exhausted", "database connection exhaustion",
     "ConnectionPoolExhausted", "sev2", "Database connection pool is exhausted; clients cannot get connections."),
    (r"out ?of ?memory|OOMKilled|MemoryError", "out of memory",
     "OutOfMemory", "sev2", "Process exceeded its memory limit and was killed."),
    (r"timed? ?out|deadline exceeded|504", "upstream timeout",
     "Timeout", "sev3", "An upstream dependency is responding too slowly."),
    (r"certificate|x509|SSL", "TLS certificate problem",
     "TLSError", "sev2", "TLS handshake failing, likely an expired or untrusted certificate."),
    (r"disk full|no space left", "disk full",
     "DiskFull", "sev2", "A volume has run out of space."),
]


def _input(prompt: str) -> str:
    m = re.search(r"<input>\n(.*?)\n</input>", prompt, re.S)
    return m.group(1) if m else ""


def _match(text: str):
    for pat, *rest in RULES:
        if re.search(pat, text, re.I):
            return pat, rest
    return None, ("unclassified error", "Unknown", "sev3", "unknown")


def router(prompt: str) -> dict:
    text = _input(prompt)
    pat, (kind, *_rest) = _match(text)
    if pat is None and not re.search(r"error|fatal|exception|fail|crash|5\d\d", text, re.I):
        return {"incident_kind": "informational", "specialists": ["log_analyst"], "reason": "mock: no error signal"}
    return {"incident_kind": kind, "specialists": ["log_analyst", "runbook_retriever", "fix_proposer"],
            "reason": f"mock rule matched: {kind}"}


def log_analyst(prompt: str) -> dict:
    text = _input(prompt)
    pat, (_kind, err, sev, cause) = _match(text)
    lines = [l for l in text.splitlines() if l.strip()]
    evidence = [l for l in lines if pat and re.search(pat, l, re.I)][:3] or lines[:1]
    svc = None
    for line in evidence + lines:
        svc = re.search(r"service[=:]\s*([\w.-]+)", line, re.I)
        if svc:
            break
    ts = re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", text)
    wants_probes = "A live service is attached" in prompt and "<observations>" not in prompt
    return {
        "probes": ["service_health", "resource_usage"] if wants_probes else [],
        "confidence": 0.6 if pat else 0.3,
        "hypotheses": [{"cause": cause, "verdict": "supported", "reason": f"rule matched: {evidence[0][:80] if evidence else ''}"},
                       {"cause": "a recent deploy introduced a regression", "verdict": "ruled_out",
                        "reason": "mock: not checked by the rule engine"}] if pat else [],
        "service": svc.group(1) if svc else "unknown",
        "error_type": err,
        "severity": sev,
        "probable_cause": cause,
        "evidence": evidence,
        "first_seen": ts.group(0) if ts else None,
    }


# error_type -> list of (action, params-builder, rollback)
PLAYBOOK = {
    "ConnectionPoolExhausted": [("rollback_deploy", lambda svc: {"service": svc}, "redeploy the current release")],
    "OutOfMemory": [("increase_memory_limit", lambda svc: {"service": svc, "memory": "1536Mi"}, "restore previous limit")],
    "Timeout": [("enable_feature_flag", lambda svc: {"flag": f"{svc}-degraded-mode"}, "")],
    "TLSError": [("rotate_certificate", lambda svc: {"domain": f"{svc}.internal"}, "restore previous cert secret")],
    "DiskFull": [("clear_disk", lambda svc: {"host": svc, "path": "/var/log"}, "none needed: rotated logs only")],
}


def _json_after(label: str, prompt: str) -> dict:
    m = re.search(label + r":\n(\{.*?\})\n", prompt, re.S)
    return json.loads(m.group(1)) if m else {}


def retriever(prompt: str) -> dict:
    analysis = _json_after("Log analysis", prompt)
    obs = prompt.split("Tool results so far:")[1].split("Steps used:")[0]
    seen = re.findall(r'"id": "([\w:.-]+)"', obs)
    if '"tool"' not in obs:
        return {"action": "search_runbooks", "query": f"{analysis.get('error_type', '')} {analysis.get('probable_cause', '')}",
                "selected": [], "notes": "mock: search runbooks"}
    if "search_incidents" not in obs:
        return {"action": "search_incidents", "query": analysis.get("error_type", ""), "selected": [], "notes": "mock"}
    return {"action": "finish", "query": None, "selected": seen[:2], "notes": "mock: top hits"}


def fix_proposer(prompt: str) -> dict:
    analysis = _json_after("Log analysis", prompt)
    svc = analysis.get("service", "unknown")
    if svc == "unknown":
        svc = "app"
    docs = re.findall(r"^\[([\w:.-]+)\]$", prompt, re.M)
    actions = [{"action": a, "params": f(svc), "rationale": "mock playbook", "rollback": rb}
               for a, f, rb in PLAYBOOK.get(analysis.get("error_type"), [])]
    if not actions:
        actions = [{"action": "open_ticket", "params": {"title": f"Investigate {svc} errors"}, "rationale": "mock", "rollback": ""}]
    if analysis.get("severity") in ("sev1", "sev2") or analysis.get("confidence", 1) < 0.5:
        actions.append({"action": "page_oncall", "params": {"team": svc}, "rationale": "escalation policy", "rollback": ""})
    criteria = [f"no {analysis.get('error_type', 'error')} errors from {svc} for 10 minutes"]
    return {"summary": f"Mock plan for {analysis.get('error_type')} on {svc}", "actions": actions,
            "citations": docs[:2], "success_criteria": criteria, "confidence": 0.6}


def verifier(prompt: str) -> dict:
    findings = prompt.split("Policy engine findings:")[1]
    blocking = '"blocking": true' in findings
    return {"verdict": "revise" if blocking else "approve",
            "issues": ["mock: blocking policy finding"] if blocking else [], "confidence": 0.7}


MOCK_HANDLERS = {"router": router, "log_analyst": log_analyst, "retriever": retriever,
                 "fix_proposer": fix_proposer, "verifier": verifier}
