"""Fail if a tracked-looking file contains a credential.

This is a repository check, not a substitute for GitHub secret scanning.
"""

from __future__ import annotations

import re
from pathlib import Path

from master_hermes.paths import repo_root

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "var",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
}
_PLACEHOLDERS = (
    "",
    "change-me",
    "changeme",
    "replace-me",
    "your-key-here",
    "example",
    "placeholder",
    "set-in-oci-vault",
)
_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"),
)


def scan(root: Path | None = None) -> list[str]:
    base = root or repo_root()
    findings: list[str] = []
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.name == ".env" or path.name.endswith(".pem") or path.suffix == ".key":
            findings.append(f"{path.relative_to(base)}: secret file name")
            continue
        if path.suffix.lower() not in {
            ".py",
            ".md",
            ".yml",
            ".yaml",
            ".json",
            ".toml",
            ".example",
            ".sh",
            ".txt",
            ".env",
        } and path.name not in {".env.example", ".gitignore"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for pattern in _PATTERNS:
            match = pattern.search(text)
            if not match:
                continue
            snippet = match.group(0)
            if _is_placeholder(snippet):
                continue
            findings.append(f"{path.relative_to(base)}: {pattern.pattern}")
            break
    return findings


def _is_placeholder(snippet: str) -> bool:
    lowered = snippet.lower()
    if any(token in lowered for token in _PLACEHOLDERS if token):
        return True
    return False
