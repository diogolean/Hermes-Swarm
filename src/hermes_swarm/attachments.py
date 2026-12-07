"""Files sent to any agent, from the panel or from a Telegram topic.

Images stay bytes when the selected text model can see them. Otherwise Gemini
describes the image and that text is what the text model reads. UI Reverse
screenshots still go through the BUILD.md study, not this path.
"""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from email import message_from_bytes
from email.policy import default
from pathlib import Path
from urllib.request import Request

from hermes_swarm.ui_reverse import IMAGE_SUFFIXES, VISION_URL

CHAT_LIMIT = 20_000_000
NOTE_LIMIT = 12_000
IMAGE_CHAT = IMAGE_SUFFIXES | {".gif"}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json"}
CHAT_SUFFIXES = IMAGE_CHAT | TEXT_SUFFIXES | {".zip", ".pdf", ".doc", ".docx"}
_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class AttachmentError(ValueError):
    """The file cannot be given to the agent."""


def model_sees_images(provider: str, model: str) -> bool:
    """True when this chat model accepts image input itself."""
    name = (model or "").lower()
    if any(token in name for token in ("embed", "tts", "whisper", "imagen", "audio")):
        return False
    if "vision" in name or name.endswith("-vl") or "llava" in name:
        return True
    if provider == "gemini":
        return True
    if provider == "openai" and any(name.startswith(prefix) for prefix in ("gpt-4o", "gpt-4.1", "gpt-5", "o3", "o4", "chatgpt-4o")):
        return True
    return False


def mime_for(name: str) -> str:
    return _MIME.get(Path(name).suffix.lower(), "application/octet-stream")


def parse_chat_upload(content_type: str, body: bytes) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """Multipart fields plus files. The tool checkbox is not consulted."""
    if len(body) > CHAT_LIMIT:
        raise AttachmentError("upload is too large")
    if "multipart/form-data" not in content_type:
        raise AttachmentError("upload is not a form")
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    message = message_from_bytes(header + body, policy=default)
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    for part in message.iter_parts():
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if not filename:
            name = part.get_param("name", header="content-disposition") or ""
            if name:
                fields[str(name)] = payload.decode("utf-8", "replace")
            continue
        safe = Path(filename).name
        suffix = Path(safe).suffix.lower()
        if suffix not in CHAT_SUFFIXES or not payload:
            raise AttachmentError("tipo de arquivo não aceito")
        files.append((safe, payload))
    if not files and not fields.get("message", "").strip():
        raise AttachmentError("message is empty")
    return fields, files


def prepare_context(message: str, files: list[tuple[str, bytes]], *, sees: bool, describe) -> tuple[str, list[tuple[str, str, bytes]]]:
    """Text the model reads, and image bytes when that model can see them."""
    notes: list[str] = []
    images: list[tuple[str, str, bytes]] = []
    for name, data in files:
        suffix = Path(name).suffix.lower()
        if suffix in IMAGE_CHAT:
            if sees:
                images.append((name, mime_for(name), data))
                notes.append(f"Imagem anexada: {name}")
            else:
                notes.append(f"Imagem {name}: {describe(name, data)}")
            continue
        if suffix == ".zip":
            notes.append(_zip_note(name, data))
        elif suffix == ".docx":
            notes.append(f"Documento {name}:\n{_clip(_docx_text(data))}")
        elif suffix == ".pdf":
            text = _pdf_text(data)
            notes.append(f"PDF {name}:\n{_clip(text)}" if text else f"PDF {name} anexado (sem texto selecionável).")
        elif suffix == ".doc":
            notes.append(f"Documento {name} anexado. O formato .doc antigo não teve o texto extraído.")
        elif suffix in TEXT_SUFFIXES:
            notes.append(f"Arquivo {name}:\n{_clip(data.decode('utf-8', 'replace'))}")
        else:
            raise AttachmentError("tipo de arquivo não aceito")
    text = (message or "").strip() or "Olhe os anexos."
    extra = "\n\n".join(notes).strip()
    if extra:
        text = f"{text}\n\n{extra}"
    return text[: NOTE_LIMIT + len(message) + 200], images


def describe_image(name: str, data: bytes, api_key: str, opener) -> str:
    """One Gemini vision paragraph. The key stays in the header, never the URL."""
    if not api_key or api_key in VISION_URL:
        raise AttachmentError("visão Gemini não conectada")
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"Descreva a imagem {name} em português, em um parágrafo, "
                            "para um modelo de texto que não enxerga. Não copie senha, token ou chave."
                        )
                    },
                    {"inlineData": {"mimeType": mime_for(name), "data": base64.b64encode(data).decode("ascii")}},
                ],
            }
        ]
    }
    request = Request(
        VISION_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
    except Exception as exc:
        text = str(exc).replace(api_key, "")
        raise AttachmentError(text[:160] or "visão falhou") from None
    if api_key.encode() in raw:
        raw = raw.replace(api_key.encode(), b"")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AttachmentError("visão falhou") from exc
    candidates = parsed.get("candidates") if isinstance(parsed, dict) else None
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else []
    text = parts[0].get("text") if parts and isinstance(parts[0], dict) else ""
    if not isinstance(text, str) or not text.strip():
        raise AttachmentError("visão falhou")
    if api_key in text:
        text = text.replace(api_key, "")
    return text.strip()[:1500]


def send_topic_text(token: str, chat_id: str, thread_id: str, text: str, *, opener) -> None:
    """Post the agent's reading into the same forum topic. No getUpdates."""
    if not token or not chat_id or not str(thread_id).isdigit() or not text.strip():
        return
    body = json.dumps({"chat_id": chat_id, "message_thread_id": int(thread_id), "text": text[:3500]}).encode()
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=30) as response:
            raw = response.read()
    except Exception as exc:
        detail = str(exc).replace(token, "")
        raise AttachmentError(detail[:160] or "telegram send failed") from None
    if token.encode() in raw:
        raw = raw.replace(token.encode(), b"")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AttachmentError("telegram send failed") from exc
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        raise AttachmentError("telegram send rejected")


def _clip(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= 4000:
        return cleaned
    return cleaned[:4000] + "…"


def _zip_note(name: str, data: bytes) -> str:
    lines = [f"Zip {name}:"]
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return f"Zip {name} anexado (arquivo inválido)."
    with archive:
        for info in archive.infolist()[:40]:
            if info.is_dir():
                continue
            label = Path(info.filename).name or info.filename
            snippet = ""
            suffix = Path(info.filename).suffix.lower()
            if suffix in TEXT_SUFFIXES and info.file_size <= 64_000:
                snippet = _clip(archive.read(info).decode("utf-8", "replace"))[:400]
            lines.append(f"- {label}" + (f": {snippet}" if snippet else ""))
    if len(lines) == 1:
        lines.append("- (vazio)")
    return "\n".join(lines)


def _docx_text(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ""
    with archive:
        if "word/document.xml" not in archive.namelist():
            return ""
        xml = archive.read("word/document.xml")
    text = re.sub(rb"<[^>]+>", b" ", xml)
    return text.decode("utf-8", "replace")


def _pdf_text(data: bytes) -> str:
    parts = re.findall(rb"\((?:\\.|[^\\)]){1,300}\)", data)
    chunks: list[str] = []
    for part in parts:
        inner = part[1:-1].replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
        chunks.append(inner.decode("latin1", "replace"))
    return " ".join(chunks).strip()
