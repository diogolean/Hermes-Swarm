"""Requested vs served model checks for the panel."""

from __future__ import annotations

import re

_ALIAS = (
    ("deepseek-flash", ("deepseek-chat", "deepseek-v4-flash")),
    ("deepseek-v4-pro", ("deepseek-reasoner",)),
    ("gemini-4-hydrogen", ("models/gemini-4-hydrogen",)),
)


def _norm(model: str) -> str:
    text = (model or "").strip().lower()
    if text.startswith("models/"):
        text = text.split("/", 1)[1]
    return re.sub(r"[^a-z0-9._+-]+", "", text)


def models_equivalent(requested: str, served: str) -> bool:
    if not served:
        return True
    a = _norm(requested)
    b = _norm(served)
    if not a or not b:
        return True
    if a == b or a in b or b in a:
        return True
    for canonical, aliases in _ALIAS:
        group = {_norm(canonical), *(_norm(item) for item in aliases)}
        if a in group and b in group:
            return True
    return False


def mismatch_banner(requested: str, served: str, served_provider: str) -> str:
    if models_equivalent(requested, served):
        return ""
    served_label = f"{served_provider} {served}".strip()
    return (
        f"⚠ Model mismatch: you selected **{requested}**, but the API served **{served_label}**. "
        "See Logs and Usage for this call."
    )