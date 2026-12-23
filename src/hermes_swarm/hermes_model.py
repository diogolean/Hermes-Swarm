"""Set the Hermes home model without rewriting the rest of config.yaml."""

from __future__ import annotations

import re

_SAFE = re.compile(r"^[A-Za-z0-9._/-]{1,64}$")
# Live GET /models for this key on 2026-12-06. deepseek-chat is not in that list.
LIVE_DEFAULT_PROVIDER = "deepseek"
LIVE_DEFAULT_MODEL = "deepseek-flash"


def require_safe(label: str, value: str) -> str:
    cleaned = value.strip()
    if not _SAFE.fullmatch(cleaned):
        raise ValueError(f"{label} must be a short model id")
    return cleaned


def set_model_block(text: str, provider: str, model: str, base_url: str | None = None) -> str:
    """Replace provider and default inside the top-level model block only."""
    provider = require_safe("provider", provider)
    model = require_safe("model", model)
    if base_url is not None and base_url != "https://api.deepseek.com/v1":
        raise ValueError("base_url must be the official DeepSeek endpoint")
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line == "model:" or line.startswith("model:")), None)
    if start is None:
        raise ValueError("config.yaml has no model block")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index] and not lines[index].startswith((" ", "\t", "#")):
            end = index
            break
    saw_provider = False
    saw_default = False
    for index in range(start + 1, end):
        stripped = lines[index].lstrip(" ")
        indent = lines[index][: len(lines[index]) - len(stripped)]
        if stripped.startswith("provider:"):
            lines[index] = f"{indent}provider: {provider}"
            saw_provider = True
        elif stripped.startswith("default:"):
            lines[index] = f"{indent}default: {model}"
            saw_default = True
        elif base_url is not None and stripped.startswith("base_url:"):
            lines[index] = f"{indent}base_url: {base_url}"
    if not saw_provider or not saw_default:
        raise ValueError("model block is missing provider or default")
    trailer = "\n" if text.endswith("\n") else ""
    return "\n".join(lines) + trailer
