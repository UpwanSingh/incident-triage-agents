from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import Agent, tagged


class Verification(BaseModel):
    verdict: Literal["approve", "revise"]
    issues: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)


def _prompt(state: dict[str, Any]) -> str:
    docs = "\n\n".join(f"[{d['id']}]\n{d['text'][:1200]}" for d in state.get("documents", []))
    return tagged(
        "verifier",
        f"Log analysis:\n{json.dumps(state['results'].get('log_analyst', {}))}\n\n"
        f"Retrieved documents:\n{docs or '(none)'}\n\n"
        f"Proposal:\n{json.dumps(state['proposal'])}\n\n"
        f"Policy engine findings:\n{json.dumps(state.get('violations', []))}\n\n"
        "Check: does the plan address the probable cause shown by the evidence? Does it follow the runbooks? "
        "Is there a less risky option? Does it assume facts the evidence does not show? "
        "Are the success criteria observable and specific to this cause? "
        "Approve a safe, proportionate containment plan even when the root trigger is still unknown, "
        "as long as it includes a step to investigate it. Any blocking policy finding means verdict must be 'revise'.\n"
        'Return JSON {"verdict": "approve"|"revise", "issues": [str], "confidence": 0..1}.',
    )


VERIFIER = Agent(
    name="verifier",
    description="Adversarially reviews the proposal against evidence, runbooks and policy findings.",
    system=(
        "You are a skeptical staff SRE reviewing a remediation plan before it reaches a human. Look for "
        "plans that do not match the evidence, skip runbook steps, or take more risk than needed."
    ),
    output=Verification,
    build_prompt=_prompt,
)
