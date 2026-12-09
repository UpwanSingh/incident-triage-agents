"""Runs an approved plan in dry-run mode and drafts a postmortem.

Commands are rendered from the policy catalog's templates, never from model text,
so a prompt-injected log cannot smuggle a shell command into execution. Live
execution is out of scope for the demo: wiring a real runner would plug in here.
"""
from __future__ import annotations

import time
from typing import Any

from .policy import ACTION_CATALOG, render_command


def dry_run(plan: dict[str, Any]) -> list[dict[str, Any]]:
    steps = []
    for i, a in enumerate(plan.get("actions", []), 1):
        spec = ACTION_CATALOG[a["action"]]
        steps.append({
            "step": i,
            "action": a["action"],
            "risk": spec.risk,
            "command": render_command(a),
            "rollback": a.get("rollback") or "",
            "verify": render_command(a, "verify"),
            "status": "dry_run_ok",
        })
    return steps


def verification_plan(plan: dict[str, Any], execution: list[dict[str, Any]]) -> dict[str, Any]:
    """What a human must confirm before the incident counts as resolved (agents never declare victory)."""
    return {
        "status": "pending",
        "criteria": [str(c) for c in plan.get("success_criteria", []) if str(c).strip()],
        "checks": [{"step": s["step"], "action": s["action"], "command": s["verify"]} for s in execution if s.get("verify")],
    }


def postmortem(incident_id: str, state: dict[str, Any], decision_note: str) -> str:
    a = state["results"].get("log_analyst", {})
    p = state.get("proposal", {})
    v = state.get("verification", {})
    steps = "\n".join(f"{s['step']}. `{s['command']}` (risk: {s['risk']}; rollback: {s['rollback'] or 'n/a'})"
                      for s in state.get("execution", []))
    evidence = "\n".join(f"    {line}" for line in a.get("evidence", []))
    return f"""# Postmortem draft: {state.get('plan', {}).get('incident_kind', 'incident')} ({incident_id})

_Generated {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}. Draft for human editing._

## Summary
- Service: {a.get('service', 'unknown')}
- Severity: {a.get('severity', 'unknown')}
- First seen: {a.get('first_seen') or 'unknown'}
- Probable cause: {a.get('probable_cause', 'unknown')}

## Evidence
{evidence or '    (none)'}

## Remediation (approved by a human, executed as dry run)
{p.get('summary', '')}

{steps}

Approver note: {decision_note or '(none)'}

## How we will know it worked
{chr(10).join(f"- [ ] {c}" for c in state.get("verification_plan", {}).get("criteria", [])) or "- [ ] (no criteria given)"}

Checks (rendered from catalog templates):
{chr(10).join(f"    {c['command']}" for c in state.get("verification_plan", {}).get("checks", []))}

## Review
Human verification: {state.get("verification_plan", {}).get("status", "pending")}{(" (" + state["verification_note"] + ")") if state.get("verification_note") else ""}

Verifier verdict: {v.get('verdict', 'n/a')} after {state.get('rounds', 0)} round(s). Confidence: {v.get('confidence', 'n/a')}.

## Follow-ups
- Confirm the cause with metrics before closing.
- Add or update the runbook if the fix differed from it.
"""
