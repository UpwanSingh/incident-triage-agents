"""Runs an approved plan and drafts a postmortem.

Commands are rendered from the policy catalog's templates, never from model text,
so a prompt-injected log cannot smuggle a shell command into execution.

`execute` applies each step through a Runner (by default the sandbox simulation in
sandbox.py), runs the step's verification check, and on a failed step stops and rolls
back the steps before it in reverse order. A real runner plugs in behind the same interface.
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


def execute(plan: dict[str, Any], runner, holds=None) -> dict[str, Any]:
    """Apply the plan step by step. Stop at the first failure and undo earlier steps, newest first.

    `holds`, when given, is called after the last step: it watches the service and returns False if the fix
    did not hold. Then every step is undone, as if the last one had failed. Autopilot uses it, because with no
    human at the keyboard a fix that only looked right for a moment must not be left in place."""
    steps = dry_run(plan)
    actions = plan.get("actions", [])
    done: list[tuple[dict, dict, Any]] = []
    failed_at = None
    for step, a in zip(steps, actions):
        params = a.get("params") or {}
        token = runner.snapshot() if hasattr(runner, "snapshot") else None
        try:
            step["output"] = runner.apply(a["action"], params)
            ok, out = runner.check(a["action"], params)
            step["check"] = {"passed": ok, "output": out}
            if not ok:
                raise RuntimeError(f"verification check failed: {out}")
            step["status"] = "applied"
            done.append((step, a, token))
        except Exception as e:  # a runner may fail in any way; the plan must still end in a known state
            step["status"], step["error"], failed_at = "failed", str(e), step["step"]
            break
    watch_failed = False
    if failed_at is None and holds is not None and done and not holds():
        watch_failed, failed_at = True, len(steps) + 1  # every step was applied and checked; undo them all
    if failed_at is not None:
        for step in steps[failed_at:]:
            step["status"] = "skipped"
        for step, a, token in reversed(done):
            if step["risk"] == "high":
                step["status"] = "applied (irreversible, not rolled back: needs a human)"
                continue
            step["rollback_output"] = runner.undo(a["action"], a.get("params") or {}, token)
            step["status"] = "rolled_back"
            if watch_failed:
                step["error"] = "the fix did not hold through the watch window"
    symptom = runner.symptom() if failed_at is None and hasattr(runner, "symptom") else None
    return {"mode": getattr(runner, "mode", "sandbox simulation"), "ok": failed_at is None,
            "failed_step": None if watch_failed else failed_at, "watch_failed": watch_failed, "steps": steps,
            "symptom": symptom}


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

## Remediation (approved by a human, run in the sandbox simulation)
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
