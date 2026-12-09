"""Runbook retriever: a tool-using agent. Each turn it either calls a search tool or finishes.

The orchestrator executes the tool calls (BM25 over runbooks, or over incident memory)
and feeds results back, up to MAX_TOOL_STEPS turns.
"""
from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import Agent, tagged

MAX_TOOL_STEPS = 3


class RetrieverStep(BaseModel):
    action: Literal["search_runbooks", "search_incidents", "finish"]
    query: str | None = None
    selected: list[str] = Field(default_factory=list, description="ids of documents to keep (on finish)")
    notes: str = ""


def _prompt(state: dict[str, Any]) -> str:
    obs = state.get("tool_observations", [])
    obs_text = "\n".join(json.dumps(o) for o in obs) or "(none yet)"
    return tagged(
        "retriever",
        "Tools:\n"
        "- search_runbooks(query): search the team's runbooks.\n"
        "- search_incidents(query): search past incidents and human feedback on earlier proposals.\n\n"
        f"Log analysis:\n{json.dumps(state['results'].get('log_analyst', {}))}\n\n"
        f"Tool results so far:\n{obs_text}\n\n"
        f"Steps used: {len(obs)} of {MAX_TOOL_STEPS}.\n"
        'Return JSON {"action": "search_runbooks"|"search_incidents"|"finish", "query": str|null, '
        '"selected": [ids], "notes": str}. On finish, select only ids that appeared in tool results '
        "and are relevant.",
    )


RETRIEVER = Agent(
    name="runbook_retriever",
    description="Searches runbooks and past incidents (tool use) for procedures that match the incident.",
    system=(
        "You find the procedures an on-call engineer should follow. Use the search tools with focused "
        "keyword queries, then finish by selecting the relevant document ids. Never select an id you did not see."
    ),
    output=RetrieverStep,
    build_prompt=_prompt,
)
