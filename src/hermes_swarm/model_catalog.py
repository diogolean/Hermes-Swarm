"""Model names and provider keys for the panel and Telegram.

A key is written to a mode-600 file and is never returned. Listing models
uses each provider's models endpoint. No job is submitted to a paid API.
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from urllib.request import Request

HTTP_USER_AGENT = "Hermes-Swarm/1.0 (+https://github.com/diogolean/Hermes-Swarm)"

from hermes_swarm.redact import redact

_CACHE_TTL_SECONDS = 180

_MODEL_ID = re.compile(r"^[A-Za-z0-9_.:@+/-]{1,120}$")

# Real ids configured in this host. The label always names the provider.
LABELS = {
    "deepseek-flash": "DeepSeek V4 Flash",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "gemini-2.5-flash": "Gemini 2.5 Flash",
    "gemini-2.5-flash-lite": "Gemini 2.5 Flash-Lite",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen · Google",
}

HYDROGEN_MODEL = "gemini-4-hydrogen"

DEFAULT_FAVORITES = (
    "deepseek-flash",
    "deepseek-v4-pro",
    "gemini-3.5-flash-lite",
)

PROVIDERS = {
    "deepseek": {
        "label": "DeepSeek",
        "kind": "chat",
        "file": "deepseek-api-key",
        "env": "DEEPSEEK_API_KEY",
        "models_url": "https://api.deepseek.com/models",
        "chat_url": "https://api.deepseek.com/v1/chat/completions",
        "auth": "bearer",
    },
    "gemini": {
        "label": "Google Gemini",
        "kind": "chat",
        "file": "gemini-api-key",
        "env": "GEMINI_API_KEY",
        "models_url": "https://generativelanguage.googleapis.com/v1beta/models",
        "chat_url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "auth": "google",
    },
    "openai": {
        "label": "OpenAI",
        "kind": "chat",
        "file": "openai-api-key",
        "env": "OPENAI_API_KEY",
        "models_url": "https://api.openai.com/v1/models",
        "chat_url": "https://api.openai.com/v1/chat/completions",
        "auth": "bearer",
    },
    "deepinfra": {
        "label": "DeepInfra",
        "kind": "chat",
        "file": "deepinfra-api-key",
        "env": "DEEPINFRA_API_KEY",
        "models_url": "https://api.deepinfra.com/v1/openai/models",
        "chat_url": "https://api.deepinfra.com/v1/openai/chat/completions",
        "auth": "bearer",
    },
    "together": {
        "label": "Together.ai",
        "kind": "chat",
        "file": "together-api-key",
        "env": "TOGETHER_API_KEY",
        "models_url": "https://api.together.xyz/v1/models",
        "chat_url": "https://api.together.xyz/v1/chat/completions",
        "auth": "bearer",
    },
    "openrouter": {
        "label": "OpenRouter",
        "kind": "chat",
        "file": "openrouter-api-key",
        "env": "OPENROUTER_API_KEY",
        "models_url": "https://openrouter.ai/api/v1/models",
        "chat_url": "https://openrouter.ai/api/v1/chat/completions",
        "auth": "bearer",
    },
    "fal": {
        "label": "fal.ai",
        "kind": "media",
        "file": "fal-api-key",
        "env": "FAL_KEY",
        "models_url": "https://api.fal.ai/v1/models",
        "chat_url": "",
        "auth": "key",
    },
}


class CatalogError(ValueError):
    """A provider key or model list cannot be used."""


def valid_model_id(model: str) -> bool:
    return bool(_MODEL_ID.fullmatch(model or ""))


def _public_label(provider: str, model_id: str, api_label: str = "") -> str:
    """Provider plus model. An API name that already starts with the provider is kept."""
    if model_id in LABELS:
        return LABELS[model_id]
    provider_label = str(PROVIDERS.get(provider, {}).get("label") or "")
    base = api_label.strip() if api_label and len(api_label.strip()) > 3 else model_id
    first = provider_label.split()[0].lower() if provider_label else ""
    if provider_label and (provider_label.lower() in base.lower() or (first and base.lower().startswith(first))):
        return base
    if provider_label:
        return f"{provider_label} {base}"
    return base


def label_for(model: str, provider: str = "") -> str:
    """Provider plus model. Short names like Flash are not used alone."""
    if model in LABELS:
        return LABELS[model]
    prefix = PROVIDERS.get(provider, {}).get("label", "")
    if prefix:
        return f"{prefix} {model}"
    return model


def provider_lists_model(home: Path | None, provider: str, model: str) -> bool:
    """True when this provider's own model list contains ``model``.

    A cached list wins. Otherwise the known ids for that provider are used.
    A key on its own is not a listing.
    """
    if provider not in PROVIDERS or not model:
        return False
    if home is not None:
        cached = _load_model_list_cache(home).get("providers", {}).get(provider)
        rows = cached.get("models") if isinstance(cached, dict) else None
        if isinstance(rows, list) and rows:
            return any(isinstance(row, dict) and str(row.get("id") or "") == model for row in rows)
    return any(str(row.get("id") or "") == model for row in _known_chat_models(provider))


def provider_for(model: str, owners: dict[str, str] | None = None) -> str:
    lowered = (model or "").lower()
    inferred = ""
    if "gemini" in lowered or lowered.startswith("models/gemini"):
        inferred = "gemini"
    elif lowered.startswith("deepseek") or "deepseek" in lowered:
        inferred = "deepseek"
    elif lowered.startswith("fal-ai/") or lowered.startswith("fal/"):
        inferred = "fal"
    elif lowered.startswith("anthropic/"):
        inferred = "openrouter"
    elif lowered.startswith("openai/"):
        inferred = "openrouter"
    elif lowered.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")) or any(token in lowered for token in ("luna", "sol", "terra")):
        inferred = "openai"
    owned = str(owners.get(model) or "") if owners else ""
    if inferred and owned and inferred != owned:
        return inferred
    return owned or inferred


def key_path(home: Path, provider: str) -> Path:
    spec = PROVIDERS.get(provider)
    if spec is None:
        raise CatalogError("unknown provider")
    return home / "secrets" / str(spec["file"])


def save_provider_key(home: Path, provider: str, value: str) -> None:
    """Store one key. The value is not returned."""
    if provider not in PROVIDERS:
        raise CatalogError("unknown provider")
    cleaned = value.strip()
    if len(cleaned) < 8 or any(character.isspace() for character in cleaned):
        raise CatalogError("provider key is missing")
    if provider == "openai" and cleaned.startswith("sk-or-"):
        raise CatalogError("OpenRouter keys belong under OpenRouter, not OpenAI")
    if provider == "openrouter" and not cleaned.startswith("sk-or-") and not cleaned.startswith("sk-"):
        raise CatalogError("provider key is missing")
    from hermes_swarm.secret_files import write_secret_text

    path = key_path(home, provider)
    write_secret_text(path, cleaned + "\n")
    invalidate_model_list_cache(home, provider)


def read_provider_key(home: Path, provider: str) -> str:
    """Read a key from the environment, the secrets file, or hermes.env."""
    import os

    spec = PROVIDERS.get(provider)
    if spec is None:
        return ""
    path = key_path(home, provider)
    if path.is_file():
        from hermes_swarm.secret_files import tighten_secret_file

        tighten_secret_file(path)
        value = path.read_text(encoding="utf-8").strip()
        if provider == "openai" and value.startswith("sk-or-"):
            return ""
        return value
    current = os.environ.get(str(spec["env"]), "").strip()
    if not current and provider == "openrouter":
        current = os.environ.get("OPEN_ROUTER_API_KEY", "").strip()
    if current:
        return current
    env_file = home / "secrets" / "hermes.env"
    name = str(spec["env"])
    if env_file.is_file():
        prefix = name + "="
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def load_owners(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(model): str(provider) for model, provider in loaded.items() if provider in PROVIDERS and valid_model_id(str(model))}


def remember_owner(path: Path, model: str, provider: str) -> None:
    if provider not in PROVIDERS or not valid_model_id(model):
        raise CatalogError("unknown model")
    owners = load_owners(path)
    owners[model] = provider
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(owners, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def load_favorites(path: Path) -> list[str]:
    if not path.is_file():
        return list(DEFAULT_FAVORITES)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return list(DEFAULT_FAVORITES)
    raw = loaded.get("favorites") if isinstance(loaded, dict) else None
    if not isinstance(raw, list):
        return list(DEFAULT_FAVORITES)
    chosen = [str(item) for item in raw if valid_model_id(str(item))]
    return chosen[:6] or list(DEFAULT_FAVORITES)


def save_favorites(path: Path, models: list[str]) -> list[str]:
    chosen = []
    for item in models:
        if valid_model_id(item) and item not in chosen:
            chosen.append(item)
        if len(chosen) == 6:
            break
    if len(chosen) < 3:
        raise CatalogError("keep between 3 and 6 favorite models")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"favorites": chosen}, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return chosen


def _headers(auth: str, key: str) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": HTTP_USER_AGENT}
    if auth == "google":
        headers["x-goog-api-key"] = key
        return headers
    if auth == "key":
        headers["Authorization"] = f"Key {key}"
        return headers
    headers["Authorization"] = f"Bearer {key}"
    return headers


def model_list_cache_path(home: Path) -> Path:
    return home / "swarm-bot" / "model-list-cache.json"


def invalidate_model_list_cache(home: Path, provider: str | None = None) -> None:
    path = model_list_cache_path(home)
    if not path.is_file():
        return
    if provider is None:
        path.unlink(missing_ok=True)
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        path.unlink(missing_ok=True)
        return
    if not isinstance(payload, dict):
        path.unlink(missing_ok=True)
        return
    providers = payload.get("providers")
    if isinstance(providers, dict) and provider in providers:
        del providers[provider]
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)


def _load_model_list_cache(home: Path) -> dict:
    path = model_list_cache_path(home)
    if not path.is_file():
        return {"providers": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"providers": {}}
    if not isinstance(payload, dict):
        return {"providers": {}}
    providers = payload.get("providers")
    return {"providers": providers if isinstance(providers, dict) else {}}


def _save_model_list_cache(home: Path, providers: dict) -> None:
    path = model_list_cache_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": providers}, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _known_chat_models(provider: str) -> list[dict[str, str | bool]]:
    rows: list[dict[str, str | bool]] = []
    seen: set[str] = set()
    for model_id, label in LABELS.items():
        if provider_for(model_id) != provider:
            continue
        seen.add(model_id)
        rows.append(
            {
                "id": model_id,
                "label": label,
                "provider": provider,
                "kind": "chat",
                "vision": _model_supports_vision(provider, model_id, {}),
            }
        )
    if provider == "deepseek":
        for model_id, label in (
            ("deepseek-chat", "DeepSeek Chat"),
            ("deepseek-reasoner", "DeepSeek Reasoner"),
        ):
            if model_id not in seen and valid_model_id(model_id):
                seen.add(model_id)
                rows.append(
                    {
                        "id": model_id,
                        "label": label,
                        "provider": provider,
                        "kind": "chat",
                        "vision": False,
                    }
                )
    return rows


def _model_supports_vision(provider: str, model_id: str, item: dict) -> bool:
    lowered = model_id.lower()
    if provider == "gemini":
        if any(token in lowered for token in ("embed", "aqa", "imagen", "veo")):
            return False
        methods = item.get("supportedGenerationMethods") if isinstance(item, dict) else None
        if isinstance(methods, list) and "generateContent" not in methods:
            return False
        return "gemini" in lowered
    if provider == "openai":
        return any(token in lowered for token in ("gpt-", "luna", "sol", "terra", "o1", "o3", "o4", "chatgpt"))
    if provider == "openrouter":
        arch = item.get("architecture") if isinstance(item, dict) else {}
        modalities = item.get("modalities") or (arch.get("input_modalities") if isinstance(arch, dict) else None)
        if isinstance(modalities, list):
            return "image" in modalities or "file" in modalities
        modality = str(item.get("modality") or arch.get("modality") or "")
        return "image" in modality
    return False


def _is_chat_model_row(provider: str, item: dict | str) -> bool:
    if isinstance(item, str):
        model_id = item
        raw: dict = {}
    else:
        model_id = str(item.get("id") or item.get("name") or "")
        raw = item
    if model_id.startswith("models/"):
        model_id = model_id.split("/", 1)[1]
    lowered = model_id.lower()
    if not valid_model_id(model_id):
        return False
    if provider == "gemini":
        methods = raw.get("supportedGenerationMethods") if isinstance(raw, dict) else None
        if isinstance(methods, list) and "generateContent" not in methods:
            return False
        if any(token in lowered for token in ("embedding", "embed", "aqa", "imagen", "veo", "tts")):
            return False
        return lowered.startswith("gemini") or lowered.startswith("gemma")
    if provider == "openai":
        if any(token in lowered for token in ("embedding", "whisper", "tts", "dall-e", "moderation", "realtime", "audio", "transcribe", "davinci")):
            return False
        return lowered.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")) or any(token in lowered for token in ("luna", "sol", "terra"))
    if provider == "deepseek":
        return "deepseek" in lowered
    if provider == "together":
        if isinstance(item, dict) and str(item.get("type") or "").lower() not in {"", "chat"}:
            return False
        return not any(token in lowered for token in ("embed", "whisper", "tts", "image", "flux", "video"))
    if provider == "deepinfra":
        return not any(token in lowered for token in ("embed", "whisper", "tts", "image"))
    if provider == "openrouter":
        if any(token in lowered for token in ("embed", "moderation", "whisper", "tts", "dalle")):
            return False
        if ":batch" in lowered:
            return False
        return "/" in model_id
    return True


def _deepinfra_pricing_quote(item: dict) -> dict[str, object] | None:
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    raw = meta.get("pricing") if isinstance(meta.get("pricing"), dict) else {}
    inp = raw.get("input_tokens") or raw.get("prompt_tokens")
    outp = raw.get("output_tokens") or raw.get("completion_tokens")
    try:
        prompt = float(inp) if inp is not None else 0.0
        completion = float(outp) if outp is not None else 0.0
    except (TypeError, ValueError):
        return None
    if prompt <= 0 and completion <= 0:
        return None
    return {
        "price_in": prompt,
        "price_out": completion,
        "unit": "per_1m_tokens",
        "estimated": False,
        "via": "via DeepInfra",
    }


def _together_pricing_quote(item: dict) -> dict[str, object] | None:
    raw = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    try:
        prompt = float(raw.get("input") if raw.get("input") is not None else 0)
        completion = float(raw.get("output") if raw.get("output") is not None else 0)
    except (TypeError, ValueError):
        return None
    if prompt <= 0 and completion <= 0:
        return None
    return {
        "price_in": prompt,
        "price_out": completion,
        "unit": "per_1m_tokens",
        "estimated": False,
        "via": "via Together",
    }


def _together_price_label(quote: dict[str, object]) -> str:
    left = quote.get("price_in", 0)
    right = quote.get("price_out", 0)
    return f"${left:g}/${right:g} per 1M · via Together"


def _deepinfra_price_label(quote: dict[str, object]) -> str:
    left = quote.get("price_in", 0)
    right = quote.get("price_out", 0)
    return f"${left:g}/${right:g} per 1M · via DeepInfra"


def _openrouter_pricing_quote(item: dict) -> dict[str, object]:
    raw = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    try:
        prompt = float(raw.get("prompt") or 0)
        completion = float(raw.get("completion") or 0)
    except (TypeError, ValueError):
        prompt = completion = 0.0
    return {
        "price_in": prompt * 1_000_000,
        "price_out": completion * 1_000_000,
        "unit": "per_1m_tokens",
        "estimated": False,
        "via": "via OpenRouter",
    }


def _openrouter_chat_models(payload: dict) -> list[dict[str, str | bool]]:
    rows = payload.get("data") or []
    found: list[dict[str, str | bool]] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        if not _is_chat_model_row("openrouter", item):
            continue
        model_id = str(item.get("id") or "")
        if not valid_model_id(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        name = str(item.get("name") or model_id.split("/")[-1])
        label = f"OpenRouter {name}"
        vision = _model_supports_vision("openrouter", model_id, item)
        if vision:
            label = f"{label} · vision"
        quote = _openrouter_pricing_quote(item)
        row: dict[str, str | bool | dict] = {
            "id": model_id,
            "label": label,
            "provider": "openrouter",
            "kind": "chat",
            "vision": vision,
            "pricing": quote,
            "price_label": _openrouter_price_label(quote),
        }
        found.append(row)
        if len(found) >= 400:
            break
    return found


def _openrouter_price_label(quote: dict[str, object]) -> str:
    left = quote.get("price_in", 0)
    right = quote.get("price_out", 0)
    return f"${left:g}/${right:g} per 1M · via OpenRouter"


def read_cached_model_quote(home: Path, model_id: str) -> dict[str, object] | None:
    cache = _load_model_list_cache(home)
    providers = cache.get("providers") if isinstance(cache.get("providers"), dict) else {}
    for provider_id in ("openrouter", "deepinfra", "together"):
        bucket = providers.get(provider_id) if isinstance(providers.get(provider_id), dict) else {}
        models = bucket.get("models") if isinstance(bucket.get("models"), list) else []
        for row in models:
            if isinstance(row, dict) and str(row.get("id") or "") == model_id:
                quote = row.get("pricing")
                if isinstance(quote, dict) and not quote.get("estimated", True):
                    return quote
    return None


def _chat_models_from_payload(provider: str, payload: dict) -> list[dict[str, str | bool]]:
    rows = payload.get("models") or payload.get("data") or []
    if not isinstance(rows, list):
        return []
    found: list[dict[str, str | bool]] = []
    seen: set[str] = set()
    for item in rows:
        if isinstance(item, str):
            if not _is_chat_model_row(provider, item):
                continue
            model_id = item.split("/", 1)[-1] if item.startswith("models/") else item
            api_label = ""
            raw_item: dict = {}
        elif isinstance(item, dict):
            if not _is_chat_model_row(provider, item):
                continue
            model_id = str(item.get("id") or item.get("name") or "")
            api_label = str(item.get("display_name") or item.get("displayName") or "")
            raw_item = item
        else:
            continue
        if model_id.startswith("models/"):
            model_id = model_id.split("/", 1)[1]
        if not valid_model_id(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        vision = _model_supports_vision(provider, model_id, raw_item if isinstance(raw_item, dict) else {})
        label = _public_label(provider, model_id, api_label)
        if vision and "vision" not in label.lower():
            label = f"{label} · vision"
        row: dict[str, str | bool | dict] = {
            "id": model_id,
            "label": label,
            "provider": provider,
            "kind": "chat",
            "vision": vision,
        }
        if provider == "deepinfra" and isinstance(raw_item, dict):
            quote = _deepinfra_pricing_quote(raw_item)
            if quote:
                row["pricing"] = quote
                row["price_label"] = _deepinfra_price_label(quote)
        if provider == "together" and isinstance(raw_item, dict):
            quote = _together_pricing_quote(raw_item)
            if quote:
                row["pricing"] = quote
                row["price_label"] = _together_price_label(quote)
        found.append(row)
        if len(found) >= 240:
            break
    return found


def _merge_known_chat_models(provider: str, rows: list[dict[str, str | bool]]) -> list[dict[str, str | bool]]:
    merged = {str(row["id"]): dict(row) for row in rows}
    for known in _known_chat_models(provider):
        kid = str(known["id"])
        if kid not in merged:
            merged[kid] = known
    return list(merged.values())


def fetch_provider_models_payload(provider: str, key: str, *, opener) -> dict:
    spec = PROVIDERS[provider]
    request = Request(str(spec["models_url"]), headers=_headers(str(spec["auth"]), key))
    try:
        with opener(request, timeout=20) as response:
            raw = response.read()
    except Exception as exc:
        text = redact(str(exc), extra=[key])
        raise CatalogError(text[:120] or "model list failed") from None
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogError("model list was not JSON") from exc
    if isinstance(payload, list):
        payload = {"data": payload}
    if not isinstance(payload, dict):
        raise CatalogError("model list was not JSON")
    return payload


def provider_chat_models(
    home: Path,
    provider: str,
    key: str,
    *,
    opener,
    force: bool = False,
) -> tuple[list[dict[str, str | bool]], str]:
    """Chat models for one provider. Uses a short on-disk cache. Returns (rows, error)."""
    cache = _load_model_list_cache(home)
    providers = cache["providers"]
    now = time.time()
    cached = providers.get(provider) if isinstance(providers.get(provider), dict) else None
    if not force and cached is not None and now - float(cached.get("fetched_at") or 0) < _CACHE_TTL_SECONDS:
        models = cached.get("models") if isinstance(cached.get("models"), list) else []
        error = str(cached.get("error") or "")
        return [dict(item) for item in models if isinstance(item, dict)], error
    error = ""
    rows: list[dict[str, str | bool]] = []
    try:
        payload = fetch_provider_models_payload(provider, key, opener=opener)
        if provider == "openrouter":
            rows = _openrouter_chat_models(payload)  # type: ignore[assignment]
        else:
            rows = _chat_models_from_payload(provider, payload)
            rows = _merge_known_chat_models(provider, rows)
    except CatalogError as exc:
        error = redact(str(exc), extra=[key])
        rows = _known_chat_models(provider)
    providers[provider] = {
        "fetched_at": now,
        "models": rows,
        "error": error,
    }
    _save_model_list_cache(home, providers)
    return rows, error


def chat_models_catalog(home: Path, *, opener, force: bool = False) -> list[dict[str, str | bool]]:
    """All chat models for providers that have a key."""
    rows: list[dict[str, str | bool]] = []
    seen: set[str] = set()
    for provider, spec in PROVIDERS.items():
        if spec["kind"] != "chat":
            continue
        key = read_provider_key(home, provider)
        if not key:
            continue
        provider_rows, _error = provider_chat_models(home, provider, key, opener=opener, force=force)
        for row in provider_rows:
            model_id = str(row.get("id") or "")
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            rows.append(row)
    return sorted(rows, key=lambda item: (str(item.get("provider") or ""), str(item.get("label") or "")))


def _models_from_payload(provider: str, payload: dict) -> list[dict[str, str]]:
    rows = payload.get("models") or payload.get("data") or []
    if not isinstance(rows, list):
        return []
    found: list[dict[str, str]] = []
    for item in rows:
        if isinstance(item, str):
            model_id = item
            api_label = ""
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("name") or "")
            api_label = str(item.get("display_name") or item.get("displayName") or "")
        else:
            continue
        if model_id.startswith("models/"):
            model_id = model_id.split("/", 1)[1]
        if not valid_model_id(model_id):
            continue
        found.append(
            {
                "id": model_id,
                "label": _public_label(provider, model_id, api_label),
                "provider": provider,
                "kind": PROVIDERS[provider]["kind"],
            }
        )
        if len(found) == 200:
            break
    return found


def list_provider_models(provider: str, key: str, *, opener) -> list[dict[str, str]]:
    """Call the provider models endpoint. The key is not copied into errors."""
    payload = fetch_provider_models_payload(provider, key, opener=opener)
    if PROVIDERS[provider]["kind"] == "chat":
        return [dict(row) for row in _chat_models_from_payload(provider, payload)]  # type: ignore[arg-type]
    return _models_from_payload(provider, payload)


def catalog_view(home: Path, *, opener=None) -> dict:
    """Providers and models. A provider without a key is marked not connected."""
    favorites = load_favorites(home / "swarm-bot" / "model-favorites.json")
    providers = []
    models: list[dict[str, str]] = []
    owners: dict[str, str] = {}
    list_errors: dict[str, str] = {}
    for provider, spec in PROVIDERS.items():
        key = read_provider_key(home, provider)
        invalid_openai = provider == "openai" and key and key.strip().startswith("sk-or-")
        if invalid_openai:
            key = ""
        entry = {
            "id": provider,
            "label": spec["label"],
            "kind": spec["kind"],
            "connected": bool(key),
            "status": "connected" if key else "not connected",
            "models": [],
        }
        if provider == "together" and not key:
            entry["status"] = "not connected"
        if key and opener is not None:
            if spec["kind"] == "chat":
                provider_rows, error = provider_chat_models(home, provider, key, opener=opener)
                entry["models"] = [dict(row) for row in provider_rows]  # type: ignore[arg-type]
                if error:
                    if provider == "together" and "403" in error:
                        entry["status"] = "Together rejected the key (403): check credits/verification"
                    else:
                        entry["status"] = f"connected (listing: {error[:80]})"
                    entry["list_error"] = error[:160]
                    list_errors[provider] = error[:160]
            else:
                try:
                    entry["models"] = list_provider_models(provider, key, opener=opener)
                except CatalogError as exc:
                    entry["status"] = f"connected (listing: {str(exc)[:80]})"
                    entry["list_error"] = str(exc)[:160]
                    list_errors[provider] = str(exc)[:160]
        elif key:
            if spec["kind"] == "chat":
                entry["models"] = [dict(row) for row in _known_chat_models(provider)]  # type: ignore[arg-type]
            else:
                entry["models"] = [
                    {"id": model, "label": label_for(model, provider), "provider": provider, "kind": spec["kind"]}
                    for model, label in LABELS.items()
                    if provider_for(model) == provider
                ]
        for model in entry["models"]:
            owners[str(model["id"])] = provider
            models.append(model)
        providers.append(entry)
    from hermes_swarm.model_routing import dedupe_catalog_models

    favorite_rows = [{"id": model, "label": label_for(model, owners.get(model, ""))} for model in favorites]
    models = dedupe_catalog_models(models, owners)
    return {
        "providers": providers,
        "models": models,
        "favorites": favorite_rows,
        "owners": owners,
        "list_errors": list_errors,
    }


def complete_direct(
    provider: str,
    model: str,
    messages: list[dict[str, str]],
    key: str,
    *,
    opener,
    images: list[tuple[str, str, bytes]] | None = None,
    runtime: dict | None = None,
    on_delta=None,
) -> str:
    """One chat completion on a connected provider. fal.ai is not a chat provider.

    `images` are attached to the last user message when that model can see.
    When `on_delta` is set, the provider stream is forwarded token by token.
    """
    spec = PROVIDERS.get(provider)
    if spec is None or spec["kind"] != "chat":
        raise CatalogError("fal.ai is for image, video, and audio")
    if not key:
        raise CatalogError("not connected")
    attached = images or []
    if provider == "gemini":
        contents = []
        for index, item in enumerate(messages):
            role = "model" if item.get("role") == "assistant" else "user"
            parts: list[dict] = [{"text": item.get("content") or ""}]
            if attached and index == len(messages) - 1 and role == "user":
                for _name, mime, data in attached:
                    parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode("ascii")}})
            contents.append({"role": role, "parts": parts})
        url = str(spec["chat_url"]).replace("{model}", model)
        if on_delta is not None:
            url = url.replace(":generateContent", ":streamGenerateContent")
            if "alt=sse" not in url:
                url += ("&" if "?" in url else "?") + "alt=sse"
        request = Request(
            url,
            data=json.dumps({"contents": contents}).encode(),
            headers={**_headers("google", key), "Content-Type": "application/json"},
            method="POST",
        )
    else:
        payload_messages: list[dict] = []
        for index, item in enumerate(messages):
            content: str | list = item.get("content") or ""
            if attached and index == len(messages) - 1 and item.get("role") != "assistant":
                content = [{"type": "text", "text": item.get("content") or ""}]
                for _name, mime, data in attached:
                    encoded = base64.b64encode(data).decode("ascii")
                    content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
            payload_messages.append({"role": item.get("role") or "user", "content": content})
        headers = {**_headers("bearer", key), "Content-Type": "application/json"}
        if provider == "openrouter":
            headers["HTTP-Referer"] = "https://hermes-swarm.local"
            headers["X-Title"] = "Hermes Swarm Bot"
        body = {"model": model, "messages": payload_messages}
        if on_delta is not None:
            body["stream"] = True
            headers = {**headers, "Accept": "text/event-stream"}
        request = Request(
            str(spec["chat_url"]),
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
    timeout = 90
    if provider == "gemini":
        chars = sum(len(str(item.get("content") or "")) for item in messages)
        if attached or chars > 120_000:
            timeout = 180
    try:
        with opener(request, timeout=timeout) as response:
            if on_delta is not None:
                from hermes_swarm.chat_stream import collect_stream_text, read_response_chunks

                text = collect_stream_text(
                    read_response_chunks(response),
                    provider=provider,
                    on_delta=on_delta,
                    runtime=runtime,
                    model=model,
                )
                if not text:
                    raise CatalogError("provider reply had no text")
                if runtime is not None:
                    runtime["provider"] = provider
                    runtime["model"] = str(runtime.get("model") or model)
                    runtime["source"] = runtime.get("source") or "stream"
                return text
            raw = response.read()
    except CatalogError:
        raise
    except Exception as exc:
        text = str(exc).replace(key, "")
        raise CatalogError(text[:160] or "provider request failed") from None
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogError("provider reply was not JSON") from exc
    if isinstance(payload, dict) and payload.get("error"):
        err = payload.get("error")
        code = ""
        message = ""
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            message = str(err.get("message") or "")
        text = f"{code} {message}".strip() or str(err)
        if "402" in text or code == "402":
            raise CatalogError("OpenRouter: insufficient credits (402)")
        raise CatalogError(redact(text[:200], extra=[key]))
    if provider == "gemini":
        candidates = payload.get("candidates") if isinstance(payload, dict) else None
        if not isinstance(candidates, list) or not candidates:
            raise CatalogError("provider reply had no text")
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if isinstance(candidates[0], dict) else []
        text = parts[0].get("text") if parts and isinstance(parts[0], dict) else ""
        if not isinstance(text, str) or not text.strip():
            raise CatalogError("provider reply had no text")
        if runtime is not None:
            runtime["provider"] = provider
            runtime["model"] = str(payload.get("modelVersion") or payload.get("model") or model)
            runtime["source"] = "response"
            _fill_runtime_usage(runtime, provider, payload)
        return text.strip()
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise CatalogError("provider reply had no text")
    message = choices[0].get("message") or {}
    content = message.get("content") if isinstance(message, dict) else ""
    if not isinstance(content, str) or not content.strip():
        raise CatalogError("provider reply had no text")
    if runtime is not None:
        runtime["provider"] = provider
        runtime["model"] = str(payload.get("model") or model)
        runtime["source"] = "response"
        _fill_runtime_usage(runtime, provider, payload)
    return content.strip()


def _fill_runtime_usage(runtime: dict, provider: str, payload: dict) -> None:
    prompt = 0
    completion = 0
    if provider == "gemini":
        meta = payload.get("usageMetadata") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            prompt = int(meta.get("promptTokenCount") or 0)
            completion = int(meta.get("candidatesTokenCount") or 0)
    else:
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict):
            prompt = int(usage.get("prompt_tokens") or 0)
            completion = int(usage.get("completion_tokens") or 0)
    runtime["prompt_tokens"] = str(prompt)
    runtime["completion_tokens"] = str(completion)
    if prompt or completion:
        try:
            from hermes_swarm.pricing import cost_usd

            usd, estimated, _basis = cost_usd(
                model=str(runtime.get("model") or ""),
                provider=str(runtime.get("provider") or provider),
                prompt_tokens=prompt,
                completion_tokens=completion,
            )
            if usd:
                runtime["cost"] = usd
                runtime["cost_estimated"] = "1" if estimated else "0"
        except Exception:
            pass
