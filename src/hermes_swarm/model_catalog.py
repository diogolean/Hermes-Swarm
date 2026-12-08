"""Model names and provider keys for the panel and Telegram.

A key is written to a mode-600 file and is never returned. Listing models
uses each provider's models endpoint. No job is submitted to a paid API.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from urllib.request import Request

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


def provider_for(model: str, owners: dict[str, str] | None = None) -> str:
    lowered = (model or "").lower()
    inferred = ""
    if "gemini" in lowered or lowered.startswith("models/gemini"):
        inferred = "gemini"
    elif lowered.startswith("deepseek") or "deepseek" in lowered:
        inferred = "deepseek"
    elif lowered.startswith("fal-ai/") or lowered.startswith("fal/"):
        inferred = "fal"
    elif lowered.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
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
    path = key_path(home, provider)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cleaned + "\n", encoding="utf-8")
    path.chmod(0o600)


def read_provider_key(home: Path, provider: str) -> str:
    """Read a key from the environment, the secrets file, or hermes.env."""
    import os

    spec = PROVIDERS.get(provider)
    if spec is None:
        return ""
    path = key_path(home, provider)
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    current = os.environ.get(str(spec["env"]), "").strip()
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
    if auth == "google":
        return {"x-goog-api-key": key}
    if auth == "key":
        return {"Authorization": f"Key {key}"}
    return {"Authorization": f"Bearer {key}"}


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
    spec = PROVIDERS[provider]
    request = Request(str(spec["models_url"]), headers=_headers(str(spec["auth"]), key))
    try:
        with opener(request, timeout=20) as response:
            raw = response.read()
    except Exception as exc:
        text = str(exc).replace(key, "")
        raise CatalogError(text[:120] or "model list failed") from None
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogError("model list was not JSON") from exc
    if not isinstance(payload, dict):
        raise CatalogError("model list was not JSON")
    return _models_from_payload(provider, payload)


def catalog_view(home: Path, *, opener=None) -> dict:
    """Providers and models. A provider without a key is marked not connected."""
    favorites = load_favorites(home / "swarm-bot" / "model-favorites.json")
    providers = []
    models: list[dict[str, str]] = []
    owners: dict[str, str] = {}
    for provider, spec in PROVIDERS.items():
        key = read_provider_key(home, provider)
        entry = {
            "id": provider,
            "label": spec["label"],
            "kind": spec["kind"],
            "connected": bool(key),
            "status": "conectado" if key else "não conectado",
            "models": [],
        }
        if key and opener is not None:
            try:
                entry["models"] = list_provider_models(provider, key, opener=opener)
            except CatalogError as exc:
                entry["status"] = f"não conectado ({str(exc)[:80]})"
                entry["connected"] = False
        elif key:
            entry["models"] = [
                {"id": model, "label": label_for(model, provider), "provider": provider, "kind": spec["kind"]}
                for model, label in LABELS.items()
                if provider_for(model) == provider
            ]
        for model in entry["models"]:
            owners[model["id"]] = provider
            models.append(model)
        providers.append(entry)
    favorite_rows = [{"id": model, "label": label_for(model, owners.get(model, ""))} for model in favorites]
    return {"providers": providers, "models": models, "favorites": favorite_rows, "owners": owners}


def complete_direct(
    provider: str,
    model: str,
    messages: list[dict[str, str]],
    key: str,
    *,
    opener,
    images: list[tuple[str, str, bytes]] | None = None,
    runtime: dict | None = None,
) -> str:
    """One chat completion on a connected provider. fal.ai is not a chat provider.

    `images` are attached to the last user message when that model can see.
    """
    spec = PROVIDERS.get(provider)
    if spec is None or spec["kind"] != "chat":
        raise CatalogError("fal.ai é para imagem, vídeo e áudio")
    if not key:
        raise CatalogError("não conectado")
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
        request = Request(
            str(spec["chat_url"]),
            data=json.dumps({"model": model, "messages": payload_messages}).encode(),
            headers={**_headers("bearer", key), "Content-Type": "application/json"},
            method="POST",
        )
    try:
        with opener(request, timeout=90) as response:
            raw = response.read()
    except Exception as exc:
        text = str(exc).replace(key, "")
        raise CatalogError(text[:160] or "provider request failed") from None
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogError("provider reply was not JSON") from exc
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
            from hermes_swarm.inference.deepseek import estimate_cost
            from hermes_swarm.inference.usage import Usage

            usd, _basis = estimate_cost(
                str(runtime.get("model") or ""),
                Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion),
            )
            if usd:
                runtime["cost"] = usd
        except Exception:
            pass
