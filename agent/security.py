"""Shared security utilities for token/secret redaction."""

import re

_SECRET_REDACTION_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|AIza[0-9A-Za-z\-_]+)\b"),
    re.compile(r"\b(xox[baprs]-[0-9A-Za-z\-]+)\b"),
)


def redact_secrets(text: str) -> str:
    """Mask common API keys, Slack tokens, GitHub PATs, and bearer tokens."""
    redacted = text
    for pattern in _SECRET_REDACTION_PATTERNS:
        redacted = pattern.sub(lambda m: f"{m.group(1)[:6]}***REDACTED***", redacted)
    return redacted
