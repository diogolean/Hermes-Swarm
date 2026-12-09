"""Requested vs served model checks and panel preflight for chat."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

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


def _norm_ids(requested: str, served: str) -> tuple[str, str]:
    a = _norm(requested)
    b = _norm(served)
    # OpenRouter often returns anthropic/claude-opus-5.5 while the catalog uses 5-5.
    a_dots = a.replace(".", "-")
    b_dots = b.replace(".", "-")
    if a_dots == b_dots:
        return a_dots, b_dots
    return a, b


def models_equivalent(requested: str, served: str) -> bool:
    if not served:
        return False
    a, b = _norm_ids(requested, served)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    for canonical, aliases in _ALIAS:
        group = {_norm(canonical), *(_norm(item) for item in aliases)}
        if a in group and b in group:
            return True
    # anthropic/claude-opus-5.5 vs anthropic/claude-opus-5-5
    if "claude" in a and "claude" in b:
        a_tail = a.split("claude", 1)[-1]
        b_tail = b.split("claude", 1)[-1]
        if a_tail and b_tail and (a_tail in b_tail or b_tail in a_tail):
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


def _load_owners(home: Path | None) -> dict[str, str]:
    if home is None:
        return {}
    path = home / "swarm-bot" / "model-owners.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def suggest_similar_models(requested: str, catalog: list[dict[str, Any]], *, limit: int = 4) -> list[dict[str, str]]:
    """Connected catalog rows nearest to the requested id."""
    from hermes_swarm.bot_agents import _nearest_models
    from hermes_swarm.model_catalog import label_for

    rows = [row for row in catalog if isinstance(row, dict) and row.get("id")]
    ids = [str(row["id"]) for row in rows]
    if not ids:
        return []
    wanted = (requested or "").strip().lower()
    tokens = [part for part in re.split(r"[^a-z0-9]+", wanted) if len(part) > 2]
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        mid = str(row.get("id") or "")
        low = mid.lower()
        score = 0
        if wanted and wanted in low:
            score += 8
        for part in tokens:
            if part in low:
                score += 2
        if "opus" in wanted and "opus" in low:
            score += 5
        if "claude" in wanted and "claude" in low:
            score += 4
        if "sonnet" in wanted and "sonnet" in low:
            score += 3
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda item: (-item[0], len(str(item[1].get("id") or "")), str(item[1].get("id") or "")))
    picked: list[dict[str, str]] = []
    seen: set[str] = set()
    for _score, row in scored:
        mid = str(row.get("id") or "")
        if not mid or mid == requested or mid in seen:
            continue
        seen.add(mid)
        picked.append(
            {
                "id": mid,
                "label": str(row.get("label") or label_for(mid)),
                "provider": str(row.get("provider") or ""),
            }
        )
        if len(picked) >= limit:
            break
    if picked:
        return picked
    for mid in _nearest_models(requested, ids, limit=limit + 2):
        if mid == requested or mid in seen:
            continue
        row = next((item for item in rows if str(item.get("id") or "") == mid), None)
        if row is None:
            continue
        picked.append(
            {
                "id": mid,
                "label": str(row.get("label") or label_for(mid)),
                "provider": str(row.get("provider") or ""),
            }
        )
        if len(picked) >= limit:
            break
    return picked


def panel_model_gate(
    home: Path | None,
    model: str,
    *,
    api_key: str,
    catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return ok and reason before an expensive chat run."""
    from hermes_swarm.model_catalog import label_for, provider_for, valid_model_id
    from hermes_swarm.model_routing import provider_chain

    requested = (model or "").strip()
    catalog = catalog or []
    catalog_ids = {str(row.get("id") or "") for row in catalog if isinstance(row, dict) and row.get("id")}

    if not requested or not valid_model_id(requested):
        return {
            "ok": False,
            "reason": f"Unknown or invalid model id: {requested or '(empty)'}",
        }

    owners = _load_owners(home)
    chain = provider_chain(home, requested, owners) if home is not None else []
    in_catalog = requested in catalog_ids
    gateway = bool((api_key or "").strip())

    if not chain:
        if gateway:
            return {"ok": True, "reason": "", "route": ["gateway"]}
        label = label_for(requested)
        return {
            "ok": False,
            "reason": (
                f"Active model **{label}** ({requested}) has no provider route. "
                "Add the right API key in Connections, or choose another model in the top selector."
            ),
        }

    if catalog and not in_catalog:
        label = label_for(requested)
        return {
            "ok": False,
            "reason": (
                f"Active model **{label}** ({requested}) is not available with connected providers "
                f"(expected route: {provider_for(requested, owners) or 'none'})."
            ),
        }

    return {"ok": True, "reason": "", "route": chain[:3]}