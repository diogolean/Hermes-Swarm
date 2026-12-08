"""Curated model pairs per provider for the panel (economy left, advanced right)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes_swarm.model_catalog import label_for, valid_model_id

DEFAULT_TIERS: dict[str, list[str]] = {
    "gemini": ["gemini-3.5-flash-lite", "gemini-4-hydrogen"],
    "deepseek": ["deepseek-flash", "deepseek-v4-pro"],
    "openai": ["gpt-4o-mini", "gpt-4o"],
}


def load_tier_map(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return dict(DEFAULT_TIERS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_TIERS)
    if not isinstance(raw, dict):
        return dict(DEFAULT_TIERS)
    merged = dict(DEFAULT_TIERS)
    for provider, pair in raw.items():
        if not isinstance(pair, list):
            continue
        ids = [str(item) for item in pair if valid_model_id(str(item))]
        if len(ids) >= 1:
            merged[str(provider)] = ids[:2]
    return merged


def panel_curated(chat_models: list[dict[str, Any]], connected: set[str], tier_map: dict[str, list[str]]) -> dict[str, Any]:
    """Models and tier chips for providers that have a saved key."""
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    curated: list[dict[str, str]] = []
    tiers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for provider in ("deepseek", "gemini", "openai", "deepinfra", "together"):
        if provider not in connected:
            continue
        pair = tier_map.get(provider) or []
        economy = pair[0] if pair else ""
        advanced = pair[1] if len(pair) > 1 else economy
        chips: dict[str, str] = {}
        for slot, model_id in (("economy", economy), ("advanced", advanced)):
            if not model_id or model_id in seen:
                continue
            row = by_id.get(model_id)
            if row is None and not valid_model_id(model_id):
                continue
            label = str((row or {}).get("label") or label_for(model_id))
            curated.append({"id": model_id, "label": label, "provider": provider})
            chips[slot] = model_id
            seen.add(model_id)
        if chips:
            tiers.append({"provider": provider, "economy": chips.get("economy", ""), "advanced": chips.get("advanced", "")})
    return {"curated": curated, "tiers": tiers}