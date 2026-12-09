from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import Agent, tagged


class LogAnalysis(BaseModel):
    service: str = Field(description="affected service or component, 'unknown' if not stated")
    error_type: str
    severity: Literal["sev1", "sev2", "sev3", "sev4"]
    probable_cause: str
    evidence: list[str] = Field(description="exact lines copied from the input that support the cause")
    first_seen: str | None = None


def _prompt(state: dict[str, Any]) -> str:
    return tagged(
        "log_analyst",
        f"Incident input:\n<input>\n{state['raw_input']}\n</input>\n\n"
        f"Evidence package computed from the input by code (counts and extracts, no interpretation):\n"
        f"<digest>\n{state.get('digest_text', '(none)')}\n</digest>\n\n"
        "Use the digest to find the signal in long or noisy input: the first error, change events that "
        "precede it, and which service errors most. A noisy warning that repeats is not necessarily the cause.\n\n"
        "Return JSON with keys service, error_type, severity (sev1 = outage, sev4 = minor), "
        "probable_cause, evidence (lines copied verbatim from the input), first_seen (timestamp or null).",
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
