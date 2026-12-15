"""Deterministic policy engine. The model proposes; this code decides what is allowed.

Agents can only propose actions from ACTION_CATALOG. Every proposal goes through
`check_proposal` before the verifier agent sees it and again before a human does.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ActionSpec:
    risk: str  # low | medium | high
    params: tuple[str, ...]
    description: str
    dry_run: str  # template of what the executor would run
    verify: str = ""  # template of the check that shows the step worked


ACTION_CATALOG: dict[str, ActionSpec] = {
    "rollback_deploy": ActionSpec("medium", ("service",), "Roll back the service to its previous release",
                                  "kubectl rollout undo deployment/{service}",
                               verify="kubectl rollout status deployment/{service} --timeout=120s"),
    "scale_replicas": ActionSpec("medium", ("service", "replicas"), "Set the replica count",
                                 "kubectl scale deployment/{service} --replicas={replicas}",
                               verify="kubectl get deployment/{service} -o jsonpath='{{.status.readyReplicas}}'"),
    "restart_service": ActionSpec("low", ("service",), "Rolling restart of the service",
                                  "kubectl rollout restart deployment/{service}",
                               verify="kubectl rollout status deployment/{service} --timeout=120s"),
    "increase_memory_limit": ActionSpec("medium", ("service", "memory"), "Raise the container memory limit",
                                        "kubectl set resources deployment/{service} --limits=memory={memory}",
                               verify="kubectl get pods -l app={service} -o jsonpath='{{.items[*].status.containerStatuses[*].restartCount}}'"),
    "rotate_certificate": ActionSpec("medium", ("domain",), "Re-issue the TLS certificate",
                                     "cmctl renew {domain}",
                               verify="echo | openssl s_client -connect {domain}:443 -servername {domain} 2>/dev/null | openssl x509 -noout -enddate"),
    "clear_disk": ActionSpec("medium", ("host", "path"), "Delete rotated logs / temp files under a safe path",
                             "ssh {host} 'find {path} -name \"*.gz\" -mtime +2 -delete'",
                               verify="ssh {host} 'df -h {path}'"),
    "expand_volume": ActionSpec("high", ("volume", "size"), "Grow a persistent volume (irreversible)",
                                "kubectl patch pvc {volume} -p '{{\"spec\":{{\"resources\":{{\"requests\":{{\"storage\":\"{size}\"}}}}}}}}'",
                               verify="kubectl get pvc {volume} -o jsonpath='{{.status.capacity.storage}}'"),
    "enable_feature_flag": ActionSpec("low", ("flag",), "Turn on a feature flag (e.g. degraded mode)",
                                      "flagctl enable {flag}",
                               verify="flagctl status {flag}"),
    "page_oncall": ActionSpec("low", ("team",), "Page the on-call engineer of a team",
                              "pagerctl trigger --team {team}",
                               verify="pagerctl status --team {team}"),
    "open_ticket": ActionSpec("low", ("title",), "Open a follow-up ticket", "ticketctl create --title \"{title}\"",
                               verify="ticketctl list --title \"{title}\""),
}

SAFE_CLEAR_PATHS = ("/var/log", "/tmp")
NON_REMEDIATING = {"page_oncall", "open_ticket"}
MAX_REPLICAS = 50
LOW_CONFIDENCE = 0.5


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
    remediating = [a for a in actions if a.get("action") not in NON_REMEDIATING]
    if remediating and not [c for c in proposal.get("success_criteria", []) if str(c).strip()]:
        v.append(Violation("success_criteria_required",
                           "a plan that changes the system must say how to confirm it worked (success_criteria)"))
    low = min(float(analysis.get("confidence", 1) or 0), float(proposal.get("confidence", 1) or 0))
    if low < LOW_CONFIDENCE and not any(a.get("action") == "page_oncall" for a in actions):
        v.append(Violation("low_confidence_needs_a_human",
                           f"confidence is {low:.2f} (below {LOW_CONFIDENCE}): the plan must page on-call so an engineer checks the diagnosis"))
    if analysis.get("severity") in ("sev1", "sev2") and not any(a.get("action") == "page_oncall" for a in actions):
        v.append(Violation("escalation_required", f"{analysis.get('severity')} requires a page_oncall step"))
    return v


def render_command(action: dict[str, Any], field: str = "dry_run") -> str:
    """Render a catalog template. Only parameters are filled in; the command text never comes from a model."""
    spec = ACTION_CATALOG[action["action"]]
    params = {k: _shell_safe(str(v)) for k, v in (action.get("params") or {}).items()}
    try:
        return getattr(spec, field).format(**params)
    except KeyError as e:
        return f"# cannot render: missing {e}"


def _shell_safe(v: str) -> str:
    """Parameters are values, not shell: strip characters that could chain or substitute commands."""
    return re.sub(r"[;&|`$<>\\\n\"']", "", v)[:200]


# ---------- autopilot: bounded autonomy for safe fixes ----------
# Autonomy is a policy setting, not a model decision. With autopilot on, a plan runs without a human only when
# code finds every condition below true. Anything else waits for a person exactly as before.
AUTOPILOT_ACTIONS = {"restart_service", "rollback_deploy", "scale_replicas", "increase_memory_limit",
                     "enable_feature_flag", "page_oncall", "open_ticket"}  # reversible by a snapshot; nothing that deletes data
AUTOPILOT_MIN_CONFIDENCE = 0.8
AUTOPILOT_MAX_CHANGES = 3


def autopilot_blockers(state: dict[str, Any]) -> list[str]:
    """Why this plan may not run without a human. An empty list means autopilot may run it."""
    out: list[str] = []
    analysis = (state.get("results") or {}).get("log_analyst") or {}
    proposal = state.get("proposal") or {}
    actions = proposal.get("actions") or []
    if not actions:
        out.append("there is no plan")
    if analysis.get("severity") in ("sev1", "sev2") and not any(a.get("action") == "page_oncall" for a in actions):
        out.append(f"{analysis.get('severity')} needs a page to on-call in the same plan, so a person knows at once")
    conf = min(float(analysis.get("confidence", 0) or 0), float(proposal.get("confidence", 1) or 0))
    if conf < AUTOPILOT_MIN_CONFIDENCE:
        out.append(f"confidence {conf:.2f} is below {AUTOPILOT_MIN_CONFIDENCE}")
    verdict = (state.get("verification") or {}).get("verdict")
    if verdict != "approve":
        out.append(f"the reviewing agent's verdict is '{verdict}', not approve")
    if any(v.get("blocking") for v in state.get("violations") or []):
        out.append("the plan breaks a policy rule")
    not_allowed = sorted({a.get("action") for a in actions} - AUTOPILOT_ACTIONS)
    if not_allowed:
        out.append(f"not on the autopilot list (data loss, external systems or irreversible): {', '.join(map(str, not_allowed))}")
    changes = [a for a in actions if a.get("action") not in NON_REMEDIATING]
    if len(changes) > AUTOPILOT_MAX_CHANGES:
        out.append(f"{len(changes)} changing steps; autopilot allows at most {AUTOPILOT_MAX_CHANGES}")
    if not changes and actions:
        out.append("the plan changes nothing, so there is nothing to run automatically")
    if state.get("steering"):
        out.append("the input contains text addressed to the agents")
    return out


def autopilot_conditions() -> dict[str, Any]:
    """The rules autopilot ran under, recorded with each decision it makes so the audit log shows them."""
    return {"actions": sorted(AUTOPILOT_ACTIONS), "min_confidence": AUTOPILOT_MIN_CONFIDENCE,
            "max_changing_steps": AUTOPILOT_MAX_CHANGES, "sev1_sev2": "only with a page to on-call in the same plan", "never": ["a contested or rejected review",
                                                                   "a policy violation", "text addressed to the agents"]}
