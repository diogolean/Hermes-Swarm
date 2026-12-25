"""Redact credential-shaped text before it is written to a log or a terminal."""

from __future__ import annotations

import re
from collections.abc import Iterable

_SECRET = re.compile(
    r"(?i)(?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*\S+"
    r"|bearer\s+[a-z0-9._\-]{8,}"
    r"|sk-[a-z0-9_\-]{8,}"
    r"|ghp_[a-z0-9]{8,}"
    r"|gho_[a-z0-9]{8,}"
    r"|ghu_[a-z0-9]{8,}"
    r"|ghs_[a-z0-9]{8,}"
    r"|github_pat_[a-z0-9_]{8,}"
    r"|xox[baprs]-[a-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def redact(text: str, extra: Iterable[str] = ()) -> str:
    if not text:
        return ""
    cleaned = _SECRET.sub("[redacted]", text)
    values = sorted({value for value in extra if value and len(value) >= 8}, key=len, reverse=True)
    for value in values:
        cleaned = cleaned.replace(value, "[redacted]")
    return cleaned
