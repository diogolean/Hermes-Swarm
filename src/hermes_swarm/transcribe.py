"""Groq Whisper transcription for the HERDZ composer.

Audio bytes and transcript text are never logged. Language is left unset so
Groq auto-detects Portuguese and English.
"""

from __future__ import annotations

import json
import re
import uuid
import urllib.error
import urllib.request
from email import message_from_bytes
from email.policy import default

GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
DEFAULT_STT_MODEL = "whisper-large-v3-turbo"
MAX_AUDIO_BYTES = 25 * 1024 * 1024
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_AUDIO_TYPES = {
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
}


class TranscribeError(ValueError):
    """The audio cannot be transcribed. The message is safe to show."""


def _safe_name(filename: str) -> str:
    name = (filename or "speech.webm").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "", name)[:80]
    return name or "speech.webm"


def audio_from_multipart(content_type: str, body: bytes) -> tuple[str, bytes]:
    if len(body) > MAX_AUDIO_BYTES + 8192:
        raise TranscribeError("audio is too large")
    if "multipart/form-data" not in (content_type or ""):
        raise TranscribeError("upload is not a form")
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    message = message_from_bytes(header + body, policy=default)
    for part in message.iter_parts():
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if not filename:
            continue
        if not payload:
            raise TranscribeError("empty audio")
        if len(payload) > MAX_AUDIO_BYTES:
            raise TranscribeError("audio is too large")
        return _safe_name(str(filename)), payload
    raise TranscribeError("empty audio")


def _multipart(model: str, filename: str, audio: bytes) -> tuple[bytes, str]:
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime = _AUDIO_TYPES.get(suffix, "application/octet-stream")
    boundary = "herdz" + uuid.uuid4().hex
    chunks = [
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="model"\r\n\r\n',
        model.encode(),
        b"\r\n",
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="response_format"\r\n\r\njson\r\n',
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {mime}\r\n\r\n".encode(),
        audio,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(chunks), boundary


def transcribe_audio(
    audio: bytes,
    filename: str,
    *,
    api_key: str,
    opener,
    model: str = "",
) -> str:
    """Send audio to Groq Whisper and return the transcript text."""
    key = (api_key or "").strip()
    if not key:
        raise TranscribeError("transcription is not configured")
    if not audio:
        raise TranscribeError("empty audio")
    if len(audio) > MAX_AUDIO_BYTES:
        raise TranscribeError("audio is too large")
    chosen = (model or DEFAULT_STT_MODEL).strip()
    if not _MODEL_RE.fullmatch(chosen):
        chosen = DEFAULT_STT_MODEL
    safe = _safe_name(filename)
    body, boundary = _multipart(chosen, safe, audio)
    request = urllib.request.Request(
        GROQ_TRANSCRIBE_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "hermes-swarm-bot/1.0 (+https://herdz.diogolean.com)",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        if key and key in detail:
            detail = detail.replace(key, "")
        raise TranscribeError("transcription failed") from None
    except Exception as exc:
        text = str(exc)
        if key and key in text:
            text = "transcription failed"
        raise TranscribeError(text[:120] or "transcription failed") from None
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise TranscribeError("transcription failed") from exc
    text = ""
    if isinstance(payload, dict):
        value = payload.get("text")
        if isinstance(value, str):
            text = value.strip()
    if not text:
        raise TranscribeError("no speech recognized")
    return text
