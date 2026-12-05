"""Redact credential-shaped text before it is written to disk."""

from __future__ import annotations

import re

_SECRET = re.compile(
    r"(?i)(?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*\S+"
    r"|bearer\s+[a-z0-9._\-]{8,}"
    r"|sk-[a-z0-9_\-]{8,}"
    r"|ghp_[a-z0-9]{8,}"
    r"|github_pat_[a-z0-9_]{8,}"
    r"|xox[baprs]-[a-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def redact(text: str) -> str:
    if not text:
        return ""
    return _SECRET.sub("[redacted]", text)
