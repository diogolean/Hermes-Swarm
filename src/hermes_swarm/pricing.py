"""Versioned USD rates for panel quotes and usage rows."""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Any

from hermes_swarm.inference.deepseek import estimate_cost as deepseek_estimate
from hermes_swarm.inference.usage import Usage
from hermes_swarm.paths import repo_root

_VIA = {
    "deepseek": "via DeepSeek",
    "gemini": "via Google",
    "openai": "via OpenAI",
    "together": "via Together",
    "deepinfra": "via DeepInfra",
    "openrouter": "via OpenRouter",
    "fal": "via fal.ai",
}


def via_label(provider: str) -> str:
    return _VIA.get(provider, f"via {provider}" if provider else "")


@lru_cache(maxsize=1)
def _table() -> dict[str, Any]:
    path = repo_root() / "data" / "pricing-table.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def quote_listing(model_id: str, provider: str) -> dict[str, Any]:
    """Per-model price snippet for the model picker."""
    table = _table()
    per = (table.get("per_million_tokens") or {}).get(model_id) or {}
    if per:
        est = bool(per.get("estimated"))
        return {
            "price_in": float(per.get("input") or 0),
            "price_out": float(per.get("output") or 0),
            "unit": "per_1m_tokens",
            "estimated": est,
            "via": via_label(provider),
        }
    defaults = (table.get("provider_defaults") or {}).get(provider) or {}
    if defaults:
        return {
            "price_in": float(defaults.get("input") or 0),
            "price_out": float(defaults.get("output") or 0),
            "unit": "per_1m_tokens",
            "estimated": True,
            "via": via_label(provider),
        }
    media = (table.get("media") or {}).get(model_id) or {}
    if media:
        return {
            "price_in": float(media.get("usd") or 0),
            "price_out": 0.0,
            "unit": str(media.get("unit") or "job"),
            "estimated": bool(media.get("estimated", True)),
            "via": via_label(provider),
        }
    return {"price_in": 0.0, "price_out": 0.0, "unit": "per_1m_tokens", "estimated": True, "via": via_label(provider)}


def format_listing_price(row: dict[str, Any]) -> str:
    quote = row.get("pricing") if isinstance(row.get("pricing"), dict) else quote_listing(str(row.get("id") or ""), str(row.get("provider") or ""))
    unit = quote.get("unit") or "per_1m_tokens"
    est = "est. " if quote.get("estimated") else ""
    via = quote.get("via") or ""
    if unit == "per_1m_tokens":
        left = f"${quote.get('price_in', 0):g}"
        right = f"${quote.get('price_out', 0):g}"
        return f"{est}{left}/{right} per 1M · {via}".strip()
    if unit == "image":
        return f"{est}${quote.get('price_in', 0):g}/image · {via}".strip()
    return f"{est}${quote.get('price_in', 0):g}/{unit} · {via}".strip()


def cost_usd(
    *,
    model: str,
    provider: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    images: int = 0,
    video_seconds: float = 0.0,
    home: Path | None = None,
) -> tuple[str | None, bool, str]:
    """Return (usd string, estimated flag, basis)."""
    if provider == "deepseek" or model.startswith("deepseek"):
        usd, basis = deepseek_estimate(
            model,
            Usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
                cache_miss_tokens=prompt_tokens,
            ),
        )
        if usd:
            return usd, False, basis
    if provider in {"openrouter", "deepinfra", "together"} and home is not None:
        from hermes_swarm.model_catalog import read_cached_model_quote

        cached = read_cached_model_quote(home, model)
        if cached and (prompt_tokens or completion_tokens):
            inp = Decimal(str(cached.get("price_in") or 0))
            outp = Decimal(str(cached.get("price_out") or 0))
            total = (Decimal(prompt_tokens) * inp + Decimal(completion_tokens) * outp) / Decimal(1_000_000)
            quantized = total.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
            return str(quantized), False, "openrouter models cache pricing"
    table = _table()
    per = (table.get("per_million_tokens") or {}).get(model) or {}
    if not per:
        per = (table.get("provider_defaults") or {}).get(provider) or {}
    if per and (prompt_tokens or completion_tokens):
        inp = Decimal(str(per.get("input") or 0))
        outp = Decimal(str(per.get("output") or 0))
        total = (Decimal(prompt_tokens) * inp + Decimal(completion_tokens) * outp) / Decimal(1_000_000)
        quantized = total.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
        version = str(table.get("version") or "")
        basis = f"pricing-table.json {version} ({table.get('sources', {}).get(provider, 'estimated')})"
        in_table = bool((table.get("per_million_tokens") or {}).get(model))
        return str(quantized), bool(per.get("estimated", not in_table)), basis
    media = (table.get("media") or {}).get(model) or {}
    if images and media:
        usd = Decimal(str(media.get("usd") or 0)) * Decimal(images)
        return str(usd.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)), True, "pricing-table media row"
    if video_seconds and media:
        usd = Decimal(str(media.get("usd") or 0)) * Decimal(str(video_seconds))
        return str(usd.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)), True, "pricing-table media row"
    return None, True, "no rate for this model"