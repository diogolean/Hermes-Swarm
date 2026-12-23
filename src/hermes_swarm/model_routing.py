"""One catalog row per model id with provider fallback order."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes_swarm.model_catalog import PROVIDERS, provider_for
from hermes_swarm.pricing import quote_listing

_NATIVE_FIRST = ("deepseek", "gemini", "openai", "together", "deepinfra", "openrouter")


def load_routing_table(home: Path) -> dict[str, Any]:
    path = home / "swarm-bot" / "model-routing.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_forced_provider(home: Path, model: str) -> str:
    path = home / "swarm-bot" / "model-force.json"
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    forced = str(payload.get(model) or payload.get("*") or "")
    return forced if forced in PROVIDERS else ""


def provider_chain(home: Path, model: str, owners: dict[str, str] | None = None) -> list[str]:
    # Look up the live function. A test patch on model_catalog must not leave
    # this module holding the patched callable after the patch is removed.
    from hermes_swarm.model_catalog import read_provider_key

    owners = owners or {}
    table = load_routing_table(home)
    forced = load_forced_provider(home, model)
    if forced and read_provider_key(home, forced):
        return [forced]
    row = table.get(model) if isinstance(table.get(model), dict) else {}
    primary = str(row.get("primary") or "") if isinstance(row, dict) else ""
    fallbacks = [str(item) for item in (row.get("fallbacks") or [])] if isinstance(row, dict) else []
    native = provider_for(model, owners)
    order: list[str] = []
    prefer_openrouter = (
        read_provider_key(home, "openrouter")
        and (
            str(model or "").startswith(("openai/", "anthropic/"))
            or (native == "openai" and not read_provider_key(home, "openai"))
        )
    )
    extra: list[str] = []
    if prefer_openrouter:
        extra.append("openrouter")
    for candidate in [primary, native, *extra, *fallbacks, *_NATIVE_FIRST]:
        if not candidate or candidate not in PROVIDERS:
            continue
        if candidate in order:
            continue
        if read_provider_key(home, candidate):
            order.append(candidate)
    return order


def dedupe_catalog_models(models: list[dict[str, Any]], owners: dict[str, str]) -> list[dict[str, Any]]:
    """Keep one row per model id (native provider wins)."""
    buckets: dict[str, dict[str, Any]] = {}
    for row in models:
        model_id = str(row.get("id") or "")
        if not model_id:
            continue
        provider = str(row.get("provider") or owners.get(model_id) or "")
        existing = buckets.get(model_id)
        if existing is None:
            buckets[model_id] = dict(row)
            buckets[model_id]["providers"] = [provider] if provider else []
            continue
        provs = list(existing.get("providers") or [])
        if provider and provider not in provs:
            provs.append(provider)
        native = provider_for(model_id, owners)
        if provider == native and str(existing.get("provider") or "") != native:
            merged = dict(row)
            merged["providers"] = provs
            buckets[model_id] = merged
        else:
            existing["providers"] = provs
    out = list(buckets.values())
    for row in out:
        provider = str(row.get("provider") or "")
        existing = row.get("pricing") if isinstance(row.get("pricing"), dict) else None
        if existing and not existing.get("estimated", True) and provider in {"openrouter", "deepinfra", "together"}:
            row["price_label"] = _price_label(existing)
        else:
            row["pricing"] = quote_listing(str(row.get("id") or ""), provider)
            row["price_label"] = _price_label(row["pricing"])
    out.sort(key=lambda item: str(item.get("label") or item.get("id") or "").lower())
    return out


def _price_label(pricing: dict[str, Any]) -> str:
    est = "est. " if pricing.get("estimated") else ""
    if pricing.get("unit") == "image":
        return f"{est}${pricing.get('price_in', 0):g}/img · {pricing.get('via', '')}"
    return (
        f"{est}${pricing.get('price_in', 0):g}/"
        f"${pricing.get('price_out', 0):g} per 1M · {pricing.get('via', '')}"
    )