"""Optional RunPod chat backends. Secrets stay out of status payloads."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.request import Request

from hermes_swarm.model_catalog import valid_model_id

CHAT_FILE = "runpod-chat.json"
MEDIA_NOTE = "RunPod is wired for ComfyUI media on port 8188. No chat model endpoint is configured."


def _clean_url(value: str) -> str:
    text = (value or "").strip().rstrip("/")
    if not text.startswith(("http://", "https://")):
        return ""
    if "@" in text.split("://", 1)[-1].split("/", 1)[0]:
        return ""
    return text


def _mode_row(raw: object, fallback_id: str, fallback_label: str) -> dict:
    row = raw if isinstance(raw, dict) else {}
    model_id = str(row.get("id") or fallback_id or "").strip()
    base_url = _clean_url(str(row.get("base_url") or ""))
    configured = bool(model_id and valid_model_id(model_id) and base_url)
    return {
        "id": model_id if configured else "",
        "label": str(row.get("label") or fallback_label),
        "base_url": base_url if configured else "",
        "configured": configured,
    }


def load_chat_modes(home: Path | None) -> dict:
    """Read non-secret RunPod chat endpoints. Missing config stays unconfigured."""
    payload = {
        "obliterated": _mode_row({}, "", "Obliterated"),
        "advanced": _mode_row({}, "", "Advanced"),
        "reason": MEDIA_NOTE,
    }
    saved: dict = {}
    if home is not None:
        path = Path(home) / "swarm-bot" / CHAT_FILE
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = {}
            if isinstance(loaded, dict):
                saved = loaded
    shared = _clean_url(str(saved.get("base_url") or os.environ.get("RUNPOD_CHAT_BASE_URL") or ""))
    obliterated = saved.get("obliterated") if isinstance(saved.get("obliterated"), dict) else {}
    advanced = saved.get("advanced") if isinstance(saved.get("advanced"), dict) else {}
    if shared and not obliterated.get("base_url"):
        obliterated = {**obliterated, "base_url": shared}
    if shared and not advanced.get("base_url"):
        advanced = {**advanced, "base_url": shared}
    payload["obliterated"] = _mode_row(
        obliterated,
        str(os.environ.get("RUNPOD_OBLITERATED_MODEL") or ""),
        "Obliterated",
    )
    payload["advanced"] = _mode_row(
        advanced,
        str(os.environ.get("RUNPOD_ADVANCED_MODEL") or ""),
        "Advanced",
    )
    if payload["obliterated"]["configured"] or payload["advanced"]["configured"]:
        payload["reason"] = ""
    elif shared:
        payload["reason"] = "A RunPod chat URL is set, but no Obliterated or Advanced model id is configured."
    return payload


def mode_for_model(home: Path | None, model: str) -> dict | None:
    wanted = (model or "").strip()
    if not wanted:
        return None
    modes = load_chat_modes(home)
    for name in ("obliterated", "advanced"):
        row = modes[name]
        if row.get("configured") and row.get("id") == wanted:
            return {"mode": name, **row}
    return None


def chat_url(base_url: str) -> str:
    root = _clean_url(base_url)
    if root.endswith("/chat/completions"):
        return root
    if root.endswith("/v1"):
        return root + "/chat/completions"
    return root + "/v1/chat/completions"


def complete_chat(base_url: str, model: str, message: str, *, opener, api_key: str = "") -> str:
    """One OpenAI-compatible chat call. The key is never copied into the error."""
    url = chat_url(base_url)
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": message}]}).encode()
    headers = {"Content-Type": "application/json"}
    secret = (api_key or os.environ.get("RUNPOD_CHAT_API_KEY") or "").strip()
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with opener(request, timeout=60) as response:
            payload = json.loads(response.read().decode())
    except Exception as exc:
        text = str(exc)
        if secret:
            text = text.replace(secret, "")
        raise ValueError(text.strip() or "RunPod chat request failed") from None
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if isinstance(choices, list) and choices:
        message_row = choices[0].get("message") if isinstance(choices[0], dict) else {}
        text = str((message_row or {}).get("content") or "").strip()
        if text:
            return text
    raise ValueError("RunPod chat returned an empty reply")
