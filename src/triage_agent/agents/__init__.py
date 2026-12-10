"""Agent definitions. Each agent is a system prompt, a prompt builder and an output schema."""
from .base import Agent
from .fix_proposer import FIX_PROPOSER
from .log_analyst import LOG_ANALYST, MAX_PROBES
from .retriever import MAX_TOOL_STEPS, RETRIEVER
from .router import ROUTER
from .verifier import VERIFIER

# Specialists the router may choose from. The orchestrator ignores any other name.
SPECIALISTS: dict[str, Agent] = {a.name: a for a in (LOG_ANALYST, RETRIEVER, FIX_PROPOSER)}

__all__ = ["Agent", "ROUTER", "SPECIALISTS", "LOG_ANALYST", "RETRIEVER", "FIX_PROPOSER", "VERIFIER", "MAX_TOOL_STEPS", "MAX_PROBES"]
