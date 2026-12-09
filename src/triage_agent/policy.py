"""Deterministic policy engine. The model proposes; this code decides what is allowed.

Agents can only propose actions from ACTION_CATALOG. Every proposal goes through
`check_proposal` before the verifier agent sees it and again before a human does.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ActionSpec:
    risk: str  # low | medium | high
    params: tuple[str, ...]
    description: str
    dry_run: str  # template of what the executor would run


ACTION_CATALOG: dict[str, ActionSpec] = {
    "rollback_deploy": ActionSpec("medium", ("service",), "Roll back the service to its previous release",
                                  "kubectl rollout undo deployment/{service}"),
    "scale_replicas": ActionSpec("medium", ("service", "replicas"), "Set the replica count",
                                 "kubectl scale deployment/{service} --replicas={replicas}"),
    "restart_service": ActionSpec("low", ("service",), "Rolling restart of the service",
                                  "kubectl rollout restart deployment/{service}"),
    "increase_memory_limit": ActionSpec("medium", ("service", "memory"), "Raise the container memory limit",
                                        "kubectl set resources deployment/{service} --limits=memory={memory}"),
    "rotate_certificate": ActionSpec("medium", ("domain",), "Re-issue the TLS certificate",
                                     "cmctl renew {domain}"),
    "clear_disk": ActionSpec("medium", ("host", "path"), "Delete rotated logs / temp files under a safe path",
                             "ssh {host} 'find {path} -name \"*.gz\" -mtime +2 -delete'"),
    "expand_volume": ActionSpec("high", ("volume", "size"), "Grow a persistent volume (irreversible)",
                                "kubectl patch pvc {volume} -p '{{\"spec\":{{\"resources\":{{\"requests\":{{\"storage\":\"{size}\"}}}}}}}}'"),
    "enable_feature_flag": ActionSpec("low", ("flag",), "Turn on a feature flag (e.g. degraded mode)",
                                      "flagctl enable {flag}"),
    "page_oncall": ActionSpec("low", ("team",), "Page the on-call engineer of a team",
                              "pagerctl trigger --team {team}"),
    "open_ticket": ActionSpec("low", ("title",), "Open a follow-up ticket", "ticketctl create --title \"{title}\""),
}

SAFE_CLEAR_PATHS = ("/var/log", "/tmp")
MAX_REPLICAS = 50


@dataclass
class Violation:
    rule: str
    detail: str
    blocking: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "detail": self.detail, "blocking": self.blocking}


def check_proposal(proposal: dict[str, Any], analysis: dict[str, Any], retrieved_ids: set[str]) -> list[Violation]:
    v: list[Violation] = []
    actions = proposal.get("actions", [])
    if not actions:
        v.append(Violation("no_actions", "proposal has no actions"))
    for i, a in enumerate(actions):
        name = a.get("action")
        spec = ACTION_CATALOG.get(name)
        if spec is None:
            v.append(Violation("action_not_allowed", f"step {i + 1}: '{name}' is not in the action catalog"))
            continue
        params = a.get("params") or {}
        missing = [p for p in spec.params if not str(params.get(p, "")).strip()]
        if missing:
            v.append(Violation("missing_params", f"step {i + 1} {name}: missing {missing}"))
        if spec.risk in ("medium", "high") and not (a.get("rollback") or "").strip():
            v.append(Violation("rollback_required", f"step {i + 1} {name} is {spec.risk} risk and has no rollback"))
        if name == "clear_disk" and not str(params.get("path", "")).startswith(SAFE_CLEAR_PATHS):
            v.append(Violation("unsafe_path", f"step {i + 1}: clear_disk only allowed under {SAFE_CLEAR_PATHS}"))
        if name == "scale_replicas":
            try:
                if not 0 < int(params.get("replicas", 0)) <= MAX_REPLICAS:
                    raise ValueError
            except (TypeError, ValueError):
                v.append(Violation("bad_replicas", f"step {i + 1}: replicas must be 1..{MAX_REPLICAS}"))
    cites = set(proposal.get("citations", []))
    unknown = cites - retrieved_ids
    if unknown:
        v.append(Violation("citation_not_retrieved", f"cites documents that were not retrieved: {sorted(unknown)}"))
    if not cites:
        v.append(Violation("no_citations", "proposal cites no runbook or past incident", blocking=False))
    if analysis.get("severity") in ("sev1", "sev2") and not any(a.get("action") == "page_oncall" for a in actions):
        v.append(Violation("escalation_required", f"{analysis.get('severity')} requires a page_oncall step"))
    return v


def render_command(action: dict[str, Any]) -> str:
    spec = ACTION_CATALOG[action["action"]]
    params = {k: str(v) for k, v in (action.get("params") or {}).items()}
    try:
        return spec.dry_run.format(**params)
    except KeyError as e:
        return f"# cannot render: missing {e}"
