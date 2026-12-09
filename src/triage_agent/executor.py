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
            "status": "dry_run_ok",
        })
    return steps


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

## Verification
Verifier verdict: {v.get('verdict', 'n/a')} after {state.get('rounds', 0)} round(s). Confidence: {v.get('confidence', 'n/a')}.

## Follow-ups
- Confirm the cause with metrics before closing.
- Add or update the runbook if the fix differed from it.
"""
