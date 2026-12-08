"""Curated model pairs per provider for the panel (economy left, advanced right)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes_swarm.model_catalog import label_for, valid_model_id

DEFAULT_TIERS: dict[str, list[str]] = {
    "gemini": ["gemini-3.5-flash-lite", "gemini-4-hydrogen"],
    "deepseek": ["deepseek-flash", "deepseek-v4-pro"],
    "openai": [],
    "deepinfra": [],
    "together": [],
}

_OPENAI_ECONOMY_HINTS = ("gpt-luna", "luna", "gpt-4o-mini", "gpt-5-nano")
_OPENAI_ADVANCED_HINTS = ("gpt-sol", "sol", "gpt-terra", "terra", "gpt-5-pro", "gpt-5")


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


def _price_in(row: dict[str, Any]) -> float:
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
    try:
        return float(pricing.get("price_in") or 999)
    except (TypeError, ValueError):
        return 999.0


def _resolve_tier_pair(provider: str, chat_models: list[dict[str, Any]], pair: list[str]) -> tuple[str, str]:
    """Use configured ids when present; otherwise pick economy/advanced from live catalog."""
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    prov_rows = [item for item in chat_models if str(item.get("provider") or "") == provider]
    economy = pair[0] if pair and pair[0] in by_id else ""
    advanced = pair[1] if len(pair) > 1 and pair[1] in by_id else ""
    if not prov_rows:
        return economy, advanced or economy
    by_cost = sorted(prov_rows, key=_price_in)
    if not economy:
        economy = str(by_cost[0].get("id") or "")
    if not economy and provider == "openai":
        for hint in _OPENAI_ECONOMY_HINTS:
            hit = next((row for row in prov_rows if hint in str(row.get("id") or "").lower()), None)
            if hit:
                economy = str(hit.get("id") or "")
                break
    if not advanced or advanced == economy:
        vision = [row for row in prov_rows if row.get("vision")]
        if provider == "openai" and prov_rows:
            for hint in _OPENAI_ADVANCED_HINTS:
                hit = next((row for row in prov_rows if hint in str(row.get("id") or "").lower()), None)
                if hit:
                    advanced = str(hit.get("id") or "")
                    break
            if not advanced and vision:
                advanced = str(vision[-1].get("id") or economy)
        elif len(by_cost) > 1:
            advanced = str(by_cost[-1].get("id") or economy)
        else:
            advanced = economy
    return economy, advanced


def panel_curated(chat_models: list[dict[str, Any]], connected: set[str], tier_map: dict[str, list[str]]) -> dict[str, Any]:
    """Models and tier chips for providers that have a saved key."""
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    curated: list[dict[str, str]] = []
    tiers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for provider in ("deepseek", "gemini", "openai", "deepinfra", "together"):
        if provider not in connected:
            continue
        pair = tier_map.get(provider) or DEFAULT_TIERS.get(provider) or []
        economy, advanced = _resolve_tier_pair(provider, chat_models, list(pair))
        chips: dict[str, str] = {}
        for slot, model_id in (("economy", economy), ("advanced", advanced)):
            if not model_id or model_id in seen:
                continue
            row = by_id.get(model_id)
            if row is None and not valid_model_id(model_id):
                continue
            label = str((row or {}).get("label") or label_for(model_id))
            entry = {"id": model_id, "label": label, "provider": provider, "kind": "chat"}
            if row and row.get("price_label"):
                entry["price_label"] = str(row["price_label"])
            if row and row.get("vision") is not None:
                entry["vision"] = bool(row.get("vision"))
            curated.append(entry)
            chips[slot] = model_id
            seen.add(model_id)
        if chips:
            economy_id = chips.get("economy", "")
            advanced_id = chips.get("advanced", "")
            tiers.append(
                {
                    "provider": provider,
                    "economy": economy_id,
                    "advanced": advanced_id,
                    "economy_label": str((by_id.get(economy_id) or {}).get("label") or label_for(economy_id)),
                    "advanced_label": str((by_id.get(advanced_id) or {}).get("label") or label_for(advanced_id)),
                    "economy_price": str((by_id.get(economy_id) or {}).get("price_label") or ""),
                    "advanced_price": str((by_id.get(advanced_id) or {}).get("price_label") or ""),
                }
            )
    return {"curated": curated, "tiers": tiers}