from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel


@dataclass(frozen=True)
class Agent:
    name: str
    description: str  # shown to the router
    system: str
    output: type[BaseModel]
    build_prompt: Callable[[dict[str, Any]], str]


def tagged(task: str, body: str) -> str:
    """Prefix a prompt with its task tag (the mock provider dispatches on it)."""
    return f"<task>{task}</task>\n{body}"
