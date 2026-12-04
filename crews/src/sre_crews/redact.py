"""Redact credential-like content before anything is logged or recorded.

Used by the crews' per-call trace lines and the game-day episode records, which
leave the pod (logs, run output, later Git). Redaction is by pattern; it is a
safety net, not a reason to put secrets where tools can read them.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

SECRET_KEY = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|apikey|authorization|credential|private[_-]?key|dsn)",
    re.I,
)

_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),  # user:password in URLs
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9_\-.=]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(
        r"(?i)((?:password|passwd|pwd|token|secret|api[_-]?key)\s*[=:]\s*)['\"]?[^\s'\",}]{4,}"
    ),
]


def redact_text(text: str, limit: int | None = None) -> str:
    """Replace credential-like substrings; optionally cut to ``limit`` characters."""
    out = text
    for pattern in _PATTERNS:
        if pattern.groups:
            out = pattern.sub(lambda m: m.group(1) + REDACTED, out)
        else:
            out = pattern.sub(REDACTED, out)
    if limit is not None and len(out) > limit:
        out = out[:limit] + f"… [{len(out) - limit} more chars]"
    return out


def redact(value: Any, limit: int | None = None) -> Any:
    """Redact a JSON-like value: secret-named keys lose their value, strings are scanned."""
    if isinstance(value, dict):
        return {
            k: (REDACTED if isinstance(k, str) and SECRET_KEY.search(k) else redact(v, limit))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v, limit) for v in value]
    if isinstance(value, str):
        return redact_text(value, limit)
    return value
