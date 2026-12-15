from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import Agent, tagged


PROBES = ("service_health", "recent_logs", "recent_changes", "resource_usage")
MAX_PROBES = 3


class Hypothesis(BaseModel):
    cause: str
    verdict: Literal["supported", "ruled_out", "inconclusive"]
    reason: str = Field(description="the evidence for or against it")


class LogAnalysis(BaseModel):
    service: str = Field(description="affected service or component, 'unknown' if not stated")
    error_type: str
    severity: Literal["sev1", "sev2", "sev3", "sev4"]
    probable_cause: str
    evidence: list[str] = Field(description="exact lines copied from the input that support the cause")
    first_seen: str | None = None
    hypotheses: list[Hypothesis] = Field(default_factory=list,
                                         description="2 or 3 candidate causes, each supported or ruled out by evidence")
    confidence: float = Field(default=0.7, ge=0, le=1, description="how sure the diagnosis is, given the evidence")
    probes: list[Literal["service_health", "recent_logs", "recent_changes", "resource_usage"]] = Field(
        default_factory=list, description="read-only checks to run on the live service before finalising")


def _tools(state: dict[str, Any]) -> str:
    tools = state.get("probe_tools")
    obs = state.get("probe_observations")
    if not tools:
        return "No live service is attached to this incident, so there are no tools: leave probes empty.\n\n"
    if obs:
        seen = "\n\n".join(f"[{o['tool']}]\n{o['output']}" for o in obs)
        return (f"You asked for these read-only checks on the live service. Results:\n<observations>\n{seen}\n</observations>\n"
                "Now finalise the diagnosis using the input and the observations. Leave probes empty.\n\n")
    listing = "\n".join(f"- {n}: {d}" for n, d in tools.items())
    return (f"A live service is attached. Before you commit to a cause you may run up to {MAX_PROBES} read-only checks "
            f"on it (they change nothing):\n{listing}\n"
            "Logs usually show the symptom, not what triggered it, and they may be stale. List the one to three checks "
            "that would best confirm or rule out your candidate causes in probes; you will get the results and "
            "answer again. State in probable_cause the specific figures the checks reveal "
            "(for example how many workers are stuck, or which limit is exceeded), because the fix depends on them.\n\n")


def _prompt(state: dict[str, Any]) -> str:
    return tagged(
        "log_analyst",
        f"Incident input:\n<input>\n{state['raw_input']}\n</input>\n\n"
        f"Evidence package computed from the input by code (counts and extracts, no interpretation):\n"
        f"<digest>\n{state.get('digest_text', '(none)')}\n</digest>\n\n"
        "Use the digest to find the signal in long or noisy input: the first error, change events that "
        "precede it, and which service errors most. A noisy warning that repeats is not necessarily the cause.\n\n"
        + _tools(state) +
        "Work like an investigator: name 2 or 3 candidate causes, test each against the evidence, and mark each "
        "supported, ruled_out or inconclusive (the evidence does not decide it) with the reason. Exactly one should end up supported, and it is the probable_cause.\n\n"
        "Return JSON with keys service, error_type, severity (sev1 = outage, sev4 = minor), "
        "probable_cause, evidence (lines copied verbatim from the input or from the observations), first_seen "
        "(timestamp or null), hypotheses ([{cause, verdict, reason}]), confidence (0..1. Be calibrated: 0.9 or more only when a log line or "
        "an observation directly shows the trigger; about 0.7 when the cause is inferred from the symptom; below 0.5 when "
        "the input shows a failure but not why, which sends it to a human), probes (names of checks to run, or []).",
    )


LOG_ANALYST = Agent(
    name="log_analyst",
    description="Parses logs and stack traces: affected service, error type, severity, probable cause, evidence lines.",
    system=(
        "You are a senior SRE reading production logs. Be precise. Quote evidence lines exactly as "
        "they appear; never invent lines. If the input does not support a conclusion, say 'unknown'."
    ),
    output=LogAnalysis,
    build_prompt=_prompt,
)
