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


_SOURCE_TAG = {
    "openrouter": "OR",
    "openai": "OA",
    "deepinfra": "DI",
    "together": "TG",
    "gemini": "",
    "deepseek": "",
}


def compact_price(row: dict[str, Any] | None) -> str:
    """Few numeric characters: input/output per 1M, no currency words."""
    pricing = (row or {}).get("pricing") if isinstance((row or {}).get("pricing"), dict) else {}
    try:
        left = float(pricing.get("price_in"))
        right = float(pricing.get("price_out"))
    except (TypeError, ValueError):
        return ""
    if left <= 0 and right <= 0:
        return ""

    def fmt(value: float) -> str:
        if value >= 10:
            return f"{value:.0f}"
        if value >= 1:
            return f"{value:.1f}".rstrip("0").rstrip(".")
        return f"{value:.2f}".rstrip("0").rstrip(".")

    return f"{fmt(left)}/{fmt(right)}"


def _family_hits(rows: list[dict[str, Any]], needle: str, banned: tuple[str, ...]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row.get("id") or "").lower()
        if ":batch" in mid or "gpt" not in mid or needle not in mid:
            continue
        if any(token in mid for token in banned):
            continue
        hits.append(row)
    return hits


def panel_curated(chat_models: list[dict[str, Any]], connected: set[str], tier_map: dict[str, list[str]]) -> dict[str, Any]:
    """Short confrontation list only: efficient model on the left, strongest on the right."""
    by_id = {str(item.get("id") or ""): item for item in chat_models if item.get("id")}
    curated: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_pair(title: str, economy: dict[str, Any] | None, advanced: dict[str, Any] | None, economy_name: str, advanced_name: str) -> None:
        if not economy or not advanced:
            return
        econ_id = str(economy.get("id") or "")
        adv_id = str(advanced.get("id") or "")
        if not econ_id or not adv_id or econ_id == adv_id:
            return
        for row, name in ((economy, economy_name), (advanced, advanced_name)):
            model_id = str(row.get("id") or "")
            if model_id in seen:
                continue
            entry = {
                "id": model_id,
                "label": name,
                "provider": str(row.get("provider") or ""),
                "kind": "chat",
                "price_label": str(row.get("price_label") or ""),
                "price_short": compact_price(row),
            }
            curated.append(entry)
            seen.add(model_id)
        econ_tag = _SOURCE_TAG.get(str(economy.get("provider") or ""), "")
        adv_tag = _SOURCE_TAG.get(str(advanced.get("provider") or ""), "")
        tiers.append(
            {
                "provider": title,
                "economy": econ_id,
                "advanced": adv_id,
                "economy_provider": str(economy.get("provider") or ""),
                "advanced_provider": str(advanced.get("provider") or ""),
                "economy_label": economy_name,
                "advanced_label": advanced_name,
                "economy_price": compact_price(economy) + (f" {econ_tag}" if econ_tag else ""),
                "advanced_price": compact_price(advanced) + (f" {adv_tag}" if adv_tag else ""),
            }
        )

    if "deepseek" in connected:
        pair = tier_map.get("deepseek") or DEFAULT_TIERS["deepseek"]
        econ = by_id.get(pair[0]) if pair else None
        adv = by_id.get(pair[1]) if len(pair) > 1 else None
        add_pair("DeepSeek", econ, adv, "DeepSeek Flash", "DeepSeek Pro")
    if "gemini" in connected:
        pair = tier_map.get("gemini") or DEFAULT_TIERS["gemini"]
        econ = by_id.get(pair[0]) if pair else None
        adv = by_id.get(pair[1]) if len(pair) > 1 else None
        add_pair("Gemini", econ, adv, "Gemini Flash", "Gemini Hydrogen")
    if "openai" in connected or "openrouter" in connected:
        luna_hits = _family_hits(chat_models, "luna", ("-pro", "pro"))
        sol_hits = _family_hits(chat_models, "sol", ("nano",))
        luna = min(luna_hits, key=_price_in) if luna_hits else None
        sol = max(sol_hits, key=_price_in) if sol_hits else None
        add_pair("GPT", luna, sol, "GPT Luna", "GPT Sol")

    return {"curated": curated, "tiers": tiers}