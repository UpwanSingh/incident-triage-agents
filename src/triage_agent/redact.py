"""Strip secrets and personal data from incident input before any model sees it."""
from __future__ import annotations

import re

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[a-z0-9._\-]{16,}")),
    ("api_key", re.compile(r"\b(?:sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_\-]{16,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("password", re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)")),
    ("conn_string_password", re.compile(r"(\w+://[^:/\s]+:)([^@\s]+)(@)")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]


def redact(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}
    for name, pat in PATTERNS:
        def sub(m: re.Match[str], name: str = name) -> str:
            counts[name] = counts.get(name, 0) + 1
            if name == "password":
                return m.group(1) + "[REDACTED]"
            if name == "conn_string_password":
                return m.group(1) + "[REDACTED]" + m.group(3)
            return f"[REDACTED:{name}]"

        text = pat.sub(sub, text)
    return text, counts
