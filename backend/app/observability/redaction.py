"""Remove secrets and personal data from text before it is logged or sent to an error tracker."""
from __future__ import annotations

import re

_PATTERNS = [
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), "[redacted-token]"),
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/\s@]+):[^@\s/]+@"), r"\1:[redacted]@"),                        # scheme://user:password@host
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization|credential)s?(\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1\2[redacted]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[redacted-key]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), "[email]"),
]
_SECRETS: set[str] = set()
MIN_SECRET_LENGTH = 6


def register_secrets(*values: str | None) -> None:
    """Values that must never appear in any log, whatever they are next to (configured passwords, keys, the cron secret)."""
    _SECRETS.update(v for v in values if v and len(v) >= MIN_SECRET_LENGTH)


def scrub(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
