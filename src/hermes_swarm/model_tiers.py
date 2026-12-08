"""Curated model pairs per provider for the panel (economy left, advanced right)."""

from __future__ import annotations

import json
import re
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

_OPENAI_ECONOMY_HINTS = ("gpt-6-luna", "gpt-5.6-luna", "gpt-luna", "luna", "gpt-5-nano")
_OPENAI_ADVANCED_HINTS = ("gpt-6.1-terra-pro", "gpt-6-luna-pro", "gpt-5.6-sol-pro", "gpt-5.6-terra-pro", "sol-pro", "terra-pro")
_ANTHROPIC_ECONOMY_HINTS = ("claude-haiku", "haiku")
_ANTHROPIC_ADVANCED_HINTS = ("claude-opus", "claude-sonnet", "claude-fable", "opus", "sonnet", "fable")

_SIZE_RE = re.compile(r"(\d{2,3})b", re.I)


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


def _deepinfra_chat_score(model_id: str) -> int:
    lowered = model_id.lower()
    if any(token in lowered for token in ("embed", "e5-", "/e5", "whisper", "tts", "image", "video", "seedream", "ltx", "flux", "rerank")):
        return -100
    if "instruct" not in lowered and "chat" not in lowered and "deepseek" not in lowered and "llama" not in lowered:
        if "glm" not in lowered and "qwen" not in lowered:
            return -20
    score = 0
    if "flash" in lowered or "lite" in lowered or "mini" in lowered:
        score -= 3
    if "70b" in lowered or "72b" in lowered:
        score += 4
    if "405b" in lowered:
        score += 6
    match = _SIZE_RE.search(lowered)
    if match:
        score += min(6, int(match.group(1)) // 15)
    if "v3.2" in lowered or "v4" in lowered:
        score += 3
    if "r1" in lowered or "reasoner" in lowered:
        score += 3
    if "pro" in lowered:
        score += 1
    return score


def _pick_by_hints(rows: list[dict[str, Any]], hints: tuple[str, ...]) -> str:
    for hint in hints:
        for row in rows:
            mid = str(row.get("id") or "")
            if ":batch" in mid:
                continue
            if hint in mid.lower():
                return mid
    return ""


def _resolve_tier_pair(provider: str, chat_models: list[dict[str, Any]], pair: list[str]) -> tuple[str, str]:
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    prov_rows = [item for item in chat_models if str(item.get("provider") or "") == provider]
    economy = pair[0] if pair and pair[0] in by_id else ""
    advanced = pair[1] if len(pair) > 1 and pair[1] in by_id else ""
    if not prov_rows:
        return economy, advanced or economy
    if provider == "deepinfra":
        ranked = sorted(prov_rows, key=lambda row: _deepinfra_chat_score(str(row.get("id") or "")))
        strong = [row for row in ranked if _deepinfra_chat_score(str(row.get("id") or "")) >= 0]
        if not economy and strong:
            economy = str(min(strong, key=_price_in).get("id") or "")
        if not advanced or advanced == economy:
            best = max(strong, key=lambda row: _deepinfra_chat_score(str(row.get("id") or ""))) if strong else None
            advanced = str(best.get("id") or economy) if best else economy
        return economy, advanced
    by_cost = sorted(prov_rows, key=_price_in)
    if not economy:
        economy = str(by_cost[0].get("id") or "")
    if not advanced or advanced == economy:
        vision = [row for row in prov_rows if row.get("vision")]
        if provider == "openai" and prov_rows:
            advanced = _pick_by_hints(prov_rows, _OPENAI_ADVANCED_HINTS) or (str(vision[-1].get("id") or economy) if vision else economy)
        elif len(by_cost) > 1:
            advanced = str(by_cost[-1].get("id") or economy)
        else:
            advanced = economy
    return economy, advanced


def _resolve_openrouter_pair(chat_models: list[dict[str, Any]], prefix: str, econ_hints: tuple[str, ...], adv_hints: tuple[str, ...]) -> tuple[str, str]:
    rows = [
        row
        for row in chat_models
        if str(row.get("provider") or "") == "openrouter" and str(row.get("id") or "").startswith(prefix)
    ]
    economy = _pick_by_hints(rows, econ_hints)
    advanced = _pick_by_hints(rows, adv_hints)
    if not economy and rows:
        economy = str(min(rows, key=_price_in).get("id") or "")
    if not advanced or advanced == economy:
        ranked = sorted(rows, key=lambda row: _price_in(row), reverse=True)
        advanced = str(ranked[0].get("id") or economy) if ranked else economy
    return economy, advanced


def panel_curated(chat_models: list[dict[str, Any]], connected: set[str], tier_map: dict[str, list[str]]) -> dict[str, Any]:
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    curated: list[dict[str, str]] = []
    tiers: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_tier(provider: str, economy: str, advanced: str) -> None:
        nonlocal curated, tiers, seen
        chips: dict[str, str] = {}
        for slot, model_id in (("economy", economy), ("advanced", advanced)):
            if not model_id or model_id in seen:
                continue
            row = by_id.get(model_id)
            if row is None and not valid_model_id(model_id):
                continue
            label = str((row or {}).get("label") or label_for(model_id))
            entry = {"id": model_id, "label": label, "provider": str((row or {}).get("provider") or provider), "kind": "chat"}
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

    for provider in ("deepseek", "gemini", "deepinfra", "together"):
        if provider not in connected:
            continue
        pair = tier_map.get(provider) or DEFAULT_TIERS.get(provider) or []
        economy, advanced = _resolve_tier_pair(provider, chat_models, list(pair))
        add_tier(provider, economy, advanced)

    if "openrouter" in connected:
        o_e, o_a = _resolve_openrouter_pair(chat_models, "openai/", _OPENAI_ECONOMY_HINTS, _OPENAI_ADVANCED_HINTS)
        add_tier("openai · OpenRouter", o_e, o_a)
        a_e, a_a = _resolve_openrouter_pair(chat_models, "anthropic/", _ANTHROPIC_ECONOMY_HINTS, _ANTHROPIC_ADVANCED_HINTS)
        add_tier("anthropic · OpenRouter", a_e, a_a)

    has_native_openai = any(str(item.get("provider") or "") == "openai" for item in chat_models)
    if "openai" in connected and has_native_openai:
        pair = tier_map.get("openai") or []
        economy, advanced = _resolve_tier_pair("openai", chat_models, list(pair))
        add_tier("openai", economy, advanced)

    return {"curated": curated, "tiers": tiers}