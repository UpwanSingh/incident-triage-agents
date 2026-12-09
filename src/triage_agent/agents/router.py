from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .base import Agent, tagged


class RouterPlan(BaseModel):
    incident_kind: str = Field(description="short label, e.g. 'database connection exhaustion'")
    specialists: list[str] = Field(description="names of specialists to run, in order")
    reason: str


def _prompt(state: dict[str, Any]) -> str:
    menu = "\n".join(f"- {name}: {desc}" for name, desc in state["specialist_menu"].items())
    return tagged(
        "router",
        f"Available specialists:\n{menu}\n\n"
        f"Incident input:\n<input>\n{state['raw_input']}\n</input>\n\n"
        'Return JSON: {"incident_kind": str, "specialists": [names], "reason": str}. '
        "Only use names from the list. Order matters: log_analyst, then runbook_retriever, then fix_proposer. "
        "For informational or healthy input that needs no action, choose only log_analyst. "
        "For anything that needs remediation, choose all three.",
    )


ROUTER = Agent(
    name="router",
    description="Reads the incident and decides which specialists to run.",
    system=(
        "You are the dispatcher of an incident-response team. Read an alert or error log, "
        "classify it, and pick the specialists needed to triage it. Pick only what helps."
    ),
    output=RouterPlan,
    build_prompt=_prompt,
)
