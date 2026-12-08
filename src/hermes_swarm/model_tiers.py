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


_DATE_SUFFIX = re.compile(r"-\d{4}(?:$|:)")
_GPT_VER = re.compile(r"gpt-(\d+(?:\.\d+)?)")
_CLAUDE_VER = re.compile(r"(haiku|opus|sonnet|fable)[.-](\d+)(?:[.-](\d+))?")
_SPARK_VER = re.compile(r"spark-(\d+(?:\.\d+)?)")
_GROK_VER = re.compile(r"grok-(\d+(?:\.\d+)?)")
_GLM_VER = re.compile(r"glm-(\d+(?:\.\d+)?)")
_PROVIDER_RANK = {"openai": 0, "gemini": 1, "deepseek": 2, "deepinfra": 3, "openrouter": 4, "together": 5}


def _usable(row: dict[str, Any]) -> bool:
    mid = str(row.get("id") or "").lower()
    if not mid or ":batch" in mid or ":tee" in mid:
        return False
    if any(token in mid for token in ("healthcare", "vision-exp", "multi-agent", "-image", "legal")):
        return False
    if _DATE_SUFFIX.search(mid):
        return False
    return True


def _cost_key(row: dict[str, Any]) -> tuple:
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
    estimated = bool(pricing.get("estimated"))
    try:
        price = float(pricing.get("price_in") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if price <= 0:
        price = 999.0
    return (1 if estimated else 0, price, _PROVIDER_RANK.get(str(row.get("provider") or ""), 9))


def _gpt_version(model_id: str) -> tuple[float, ...]:
    match = _GPT_VER.search(model_id.lower())
    if not match:
        return (0.0,)
    return tuple(float(part) for part in match.group(1).split("."))


def _claude_version_text(model_id: str) -> str:
    match = _CLAUDE_VER.search(model_id.lower())
    if not match:
        return ""
    minor = match.group(3)
    return f"{match.group(2)}.{minor}" if minor else match.group(2)


def _claude_version_key(model_id: str) -> tuple[float, ...]:
    text = _claude_version_text(model_id)
    if not text:
        return (0.0,)
    return tuple(float(part) for part in text.split("."))


def _pick_cheap(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    usable = [row for row in rows if _usable(row)]
    return min(usable, key=_cost_key) if usable else None


def _pick_latest(rows: list[dict[str, Any]], version_of) -> dict[str, Any] | None:
    usable = [row for row in rows if _usable(row)]
    if not usable:
        return None
    best = max(version_of(str(row.get("id") or "")) for row in usable)
    pool = [row for row in usable if version_of(str(row.get("id") or "")) == best]
    plain = [row for row in pool if "-pro" not in str(row.get("id") or "").lower()]
    return min(plain or pool, key=_cost_key)


def _gpt_label(row: dict[str, Any], kind: str) -> str:
    match = _GPT_VER.search(str(row.get("id") or "").lower())
    version = match.group(1) if match else ""
    base = "GPT Luna" if kind == "economy" else "GPT Sol"
    return f"{base} {version}".strip()


def _claude_label(row: dict[str, Any], kind: str) -> str:
    version = _claude_version_text(str(row.get("id") or ""))
    base = "Claude Haiku" if kind == "economy" else "Claude Opus"
    return f"{base} {version}".strip()


def _muse_label(row: dict[str, Any], kind: str) -> str:
    if kind == "advanced":
        return "Muse Wonder"
    match = _SPARK_VER.search(str(row.get("id") or "").lower())
    version = match.group(1) if match else ""
    return f"Muse Spark {version}".strip()


def _grok_label(row: dict[str, Any], _kind: str) -> str:
    match = _GROK_VER.search(str(row.get("id") or "").lower())
    version = match.group(1) if match else ""
    return f"Grok {version}".strip()


def _glm_label(row: dict[str, Any], kind: str) -> str:
    match = _GLM_VER.search(str(row.get("id") or "").lower())
    version = match.group(1) if match else ""
    suffix = " Flash" if kind == "economy" else ""
    return f"GLM {version}{suffix}".strip()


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

    routed = "openai" in connected or "openrouter" in connected or "deepinfra" in connected

    if routed:
        lunas = [
            row for row in chat_models
            if "gpt" in str(row.get("id") or "").lower() and "luna" in str(row.get("id") or "").lower() and "lunaris" not in str(row.get("id") or "").lower() and "-pro" not in str(row.get("id") or "").lower()
        ]
        sols = [
            row for row in chat_models
            if "gpt" in str(row.get("id") or "").lower() and "sol" in str(row.get("id") or "").lower() and "solar" not in str(row.get("id") or "").lower() and "nano" not in str(row.get("id") or "").lower()
        ]
        luna = _pick_cheap(lunas)
        sol = _pick_latest(sols, _gpt_version)
        add_pair("GPT", luna, sol, _gpt_label(luna, "economy") if luna else "", _gpt_label(sol, "advanced") if sol else "")

        haiku = [row for row in chat_models if "claude" in str(row.get("id") or "").lower() and "haiku" in str(row.get("id") or "").lower()]
        opus = [row for row in chat_models if "claude" in str(row.get("id") or "").lower() and "opus" in str(row.get("id") or "").lower()]
        left = _pick_cheap(haiku)
        right = _pick_latest(opus, _claude_version_key)
        add_pair("Claude", left, right, _claude_label(left, "economy") if left else "", _claude_label(right, "advanced") if right else "")

        sparks = [row for row in chat_models if "muse-spark" in str(row.get("id") or "").lower()]
        wonders = [row for row in chat_models if "muse-wonder" in str(row.get("id") or "").lower()]
        spark = _pick_latest(sparks, lambda mid: tuple(float(part) for part in (_SPARK_VER.search(mid.lower()).group(1).split(".") if _SPARK_VER.search(mid.lower()) else ["0"])))
        wonder = _pick_cheap(wonders)
        add_pair("Muse", spark, wonder, _muse_label(spark, "economy") if spark else "", _muse_label(wonder, "advanced") if wonder else "")

        grok_fast_row = _pick_cheap([row for row in chat_models if "grok-4.20" in str(row.get("id") or "").lower()])
        grok_top_row = _pick_cheap([row for row in chat_models if re.search(r"grok-4\.7(?:$|[^0-9])", str(row.get("id") or "").lower())])
        add_pair(
            "Grok",
            grok_fast_row,
            grok_top_row,
            _grok_label(grok_fast_row, "economy") if grok_fast_row else "",
            _grok_label(grok_top_row, "advanced") if grok_top_row else "",
        )
        flashes = [
            row for row in chat_models
            if "glm" in str(row.get("id") or "").lower() and "flash" in str(row.get("id") or "").lower() and "flashx" not in str(row.get("id") or "").lower()
        ]
        flags = [
            row for row in chat_models
            if "glm" in str(row.get("id") or "").lower() and "flash" not in str(row.get("id") or "").lower() and not any(token in str(row.get("id") or "").lower() for token in ("air", "turbo", "-v", "prime"))
        ]
        flash = _pick_cheap(flashes)
        flagship = _pick_latest(flags, lambda mid: tuple(float(part) for part in (_GLM_VER.search(mid.lower()).group(1).split(".") if _GLM_VER.search(mid.lower()) else ["0"])))
        add_pair("GLM", flash, flagship, _glm_label(flash, "economy") if flash else "", _glm_label(flagship, "advanced") if flagship else "")

    if "gemini" in connected or "openrouter" in connected:
        flash_rows = [row for row in chat_models if str(row.get("id") or "").lower().endswith("gemini-3.5-flash-lite") or str(row.get("id") or "").lower().endswith("gemini-3.5-flash-lite")]
        flash_rows = [row for row in chat_models if str(row.get("id") or "").lower().split("/")[-1] == "gemini-3.5-flash-lite"]
        hydrogen = [row for row in chat_models if str(row.get("id") or "").lower().split("/")[-1] == "gemini-4-hydrogen"]
        left = _pick_cheap(flash_rows)
        right = _pick_cheap(hydrogen)
        add_pair("Gemini", left, right, "Gemini Flash 3.5", "Gemini Hydrogen 4")

    if "deepseek" in connected or "openrouter" in connected or "deepinfra" in connected:
        flashes = [
            row for row in chat_models
            if "deepseek" in str(row.get("id") or "").lower() and "v4.1" in str(row.get("id") or "").lower() and "flash" in str(row.get("id") or "").lower() and "vision" not in str(row.get("id") or "").lower()
        ]
        if not flashes:
            pair = tier_map.get("deepseek") or DEFAULT_TIERS["deepseek"]
            flashes = [by_id[pair[0]]] if pair and pair[0] in by_id else []
        pros = [row for row in chat_models if str(row.get("id") or "").lower().split("/")[-1] in {"deepseek-v4-pro", "deepseek-v4-pro"}]
        if not pros:
            pair = tier_map.get("deepseek") or DEFAULT_TIERS["deepseek"]
            pros = [by_id[pair[1]]] if len(pair) > 1 and pair[1] in by_id else []
        left = _pick_cheap(flashes)
        right = _pick_cheap(pros)
        econ_name = "DeepSeek V4.1 Flash" if left and "v4.1" in str(left.get("id") or "").lower() else "DeepSeek V4 Flash"
        add_pair("DeepSeek", left, right, econ_name, "DeepSeek V4 Pro")

    return {"curated": curated, "tiers": tiers}