"""Files sent to any agent, from the panel or from a Telegram topic.

Bytes are saved under the Hermes home, which the gateway container sees as
/opt/data. Gemini reads images, video, and long PDFs before the text model
runs. That read does not depend on the model selected in the panel. UI Reverse
screenshots dropped on the study form still go through the BUILD.md study.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes
from email.policy import default
from pathlib import Path
from urllib.request import Request

from hermes_swarm.ui_reverse import IMAGE_SUFFIXES, vision_url

MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024
PANEL_UPLOAD_LIMIT = MAX_UPLOAD_FILE_BYTES + (5 * 1024 * 1024)
CHAT_LIMIT = PANEL_UPLOAD_LIMIT
NOTE_LIMIT = 48_000
IMAGE_CHAT = IMAGE_SUFFIXES | {".gif", ".bmp"}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json"}
VIDEO_SUFFIXES = {".mp4", ".webm", ".mov", ".mkv"}
AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}
CHAT_SUFFIXES = IMAGE_CHAT | TEXT_SUFFIXES | VIDEO_SUFFIXES | AUDIO_SUFFIXES | {".zip", ".pdf", ".doc", ".docx"}
IMAGE_MODEL = "gemini-3.5-flash-lite"
RICH_MODEL = "gemini-3.8-flash"
# Panel chat: max still images sent to Gemini vision or native multimodal per turn.
MAX_IMAGES = 120
MAX_VIDEO_BYTES = 8_000_000
LONG_PDF_BYTES = 80_000
_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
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


def image_content_parts(images: list[tuple[str, str, bytes]], *, limit: int = 12) -> list[dict]:
    """OpenAI image_url parts. Hermes attaches these natively or runs vision_analyze."""
    parts: list[dict] = []
    for name, mime, data in images[:limit]:
        payload, used = _compact_image(data, mime)
        encoded = base64.b64encode(payload).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{used};base64,{encoded}", "detail": "high"}})
        if len(encoded) > 1_800_000:
            parts.pop()
            parts.append({"type": "text", "text": f"{Path(name).name} stayed on disk: too large for the request body."})
    return parts


def _compact_image(data: bytes, mime: str) -> tuple[bytes, str]:
    """Shrink a screenshot when Pillow is installed. The original stays on disk."""
    try:
        from PIL import Image
    except ImportError:
        return data, mime if mime.startswith("image/") else "image/png"
    try:
        image = Image.open(io.BytesIO(data))
        image.thumbnail((1024, 1024))
        if image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=70)
        shrunk = out.getvalue()
    except Exception:
        return data, mime if mime.startswith("image/") else "image/png"
    if len(shrunk) < len(data):
        return shrunk, "image/jpeg"
    return data, mime if mime.startswith("image/") else "image/png"


def model_sees_images(provider: str, model: str) -> bool:
    """True when this chat model accepts image input itself."""
    name = (model or "").lower()
    if any(token in name for token in ("embed", "tts", "whisper", "imagen", "audio")):
        return False
    if "vision" in name or name.endswith("-vl") or "llava" in name:
        return True
    if provider == "gemini":
        return True
    if provider in {"openai", "openrouter"} and (
        any(name.startswith(prefix) for prefix in ("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "o3", "o4", "chatgpt-4o", "openai/"))
        or any(token in name for token in ("luna", "sol", "terra"))
    ):
        return "nano" not in name or "vision" in name
    if provider == "openrouter" and (
        name.startswith("anthropic/") or "vision" in name or "-vl" in name
    ):
        return "nano" not in name or "vision" in name
    return False


def mime_for(name: str) -> str:
    return _MIME.get(Path(name).suffix.lower(), "application/octet-stream")


def parse_chat_upload(content_type: str, body: bytes) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """Multipart fields plus files. The tool checkbox is not consulted."""
    if len(body) > CHAT_LIMIT:
        raise AttachmentError(f"upload is too large (max {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB per request)")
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
        if not safe or safe in {".", ".."} or not payload:
            raise AttachmentError("file is empty")
        files.append((safe, payload))
    if not files and not fields.get("message", "").strip():
        raise AttachmentError("message is empty")
    return fields, files


def stage_files(home: Path, session: str, files: list[tuple[str, bytes]], owner: tuple[int, int] | None) -> dict:
    """Save every file before the model is called. The browser only receives container paths."""
    expanded = _expand(files)
    if not expanded:
        raise AttachmentError("file is empty")
    stored = _store(home, session, expanded, owner)
    token = uuid.uuid4().hex
    manifest = {
        "id": token,
        "session": session,
        "files": [
            {"name": name, "size": len(data), "host": host, "path": container, "kind": _kind(name)}
            for name, data, host, container in stored
        ],
    }
    path = home / "swarm-bot" / "staged" / f"{token}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    path.chmod(0o644)
    public = [{"name": item["name"], "size": item["size"], "path": item["path"], "kind": item["kind"]} for item in manifest["files"]]
    return {"id": token, "files": public, "images": sum(1 for item in public if item["kind"] == "image")}


def load_staged(home: Path, token: str) -> list[tuple[str, bytes, str, str]]:
    if not re.fullmatch(r"[a-f0-9]{32}", token or ""):
        raise AttachmentError("attachment is invalid")
    path = home / "swarm-bot" / "staged" / f"{token}.json"
    if not path.is_file():
        raise AttachmentError("attachments were not saved")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AttachmentError("attachments were not saved") from exc
    root = (home / "attachments").resolve()
    prepared: list[tuple[str, bytes, str, str]] = []
    for item in raw.get("files") or []:
        if not isinstance(item, dict):
            continue
        host = Path(str(item.get("host") or ""))
        try:
            resolved = host.resolve()
        except OSError as exc:
            raise AttachmentError("attachments were not saved") from exc
        if not host.is_file() or root not in resolved.parents:
            raise AttachmentError("attachments were not saved")
        prepared.append((str(item.get("name") or host.name), host.read_bytes(), str(host), str(item.get("path") or "")))
    if not prepared:
        raise AttachmentError("attachments were not saved")
    return prepared


def citation(prepared: list[tuple[str, bytes, str, str]], *, browse_id: str = "") -> str:
    """One line the reply always carries, so a saved file cannot be denied."""
    if not prepared:
        return ""
    names = [Path(item[0]).name for item in prepared]
    texts = [name for name in names if Path(name).suffix.lower() in TEXT_SUFFIXES | {".pdf"}]
    shown = texts + [name for name in names if name not in texts][:4]
    extra = len(names) - len(shown)
    label = ", ".join(shown)
    if extra > 0:
        label += f" and {extra} more"
    folder = ""
    for item in prepared:
        if item[2]:
            folder = str(Path(item[2]).parent)
            break
    where = f" (host folder: {folder})" if folder else ""
    browse_bit = (
        f" Browse/download: /api/attachments/browse?id={browse_id}"
        f" · Zip: /api/attachments/archive?id={browse_id}"
        if browse_id
        else ""
    )
    return f"Files saved on the Hermes host{where}: {label}.{browse_bit}"


def prepare_context(
    message: str,
    files: list[tuple[str, bytes]],
    *,
    sees: bool,
    describe,
    home: Path | None = None,
    session: str = "panel",
    owner: tuple[int, int] | None = None,
    prepared: list[tuple[str, bytes, str, str]] | None = None,
    on_progress=None,
    native_vision_model: str = "",
) -> tuple[str, list[tuple[str, str, bytes]], dict]:
    """Text the model reads, optional native image bytes, and the Gemini ledger.

    When ``sees`` is true, image bytes go to the chat model and Gemini is skipped
    for still images. Video and PDF still use Gemini when the chat model cannot read them.
    """
    if prepared is None:
        expanded = _expand(files)
        stored = _store(home, session, expanded, owner) if home is not None else [(name, data, "", "") for name, data in expanded]
    else:
        stored = prepared
    notes: list[str] = []
    images: list[tuple[str, str, bytes]] = []
    vision: dict = {"read": 0, "images": 0, "models": [], "errors": [], "seal": "", "error": ""}
    image_reads = 0
    image_jobs: list[tuple[str, bytes, str]] = []
    for name, data, host_path, container_path in stored:
        kind = _kind(name)
        where = container_path or host_path
        if kind == "image":
            vision["images"] += 1
            if image_reads >= MAX_IMAGES:
                continue
            image_reads += 1
            if sees:
                images.append((Path(name).name, mime_for(name), data))
                continue
            image_jobs.append((name, data, where))
            continue
        if kind == "video":
            notes.append(_video_note(name, data, where, describe, vision))
            continue
        if kind == "pdf":
            notes.append(_pdf_note(name, data, where, describe, vision))
            continue
        if kind == "docx":
            notes.append(_located(name, where, _clip(_docx_text(data)) or "no text extracted"))
        elif kind == "doc":
            notes.append(_located(name, where, "legacy .doc file, no text extracted"))
        elif kind == "text":
            notes.append(_located(name, where, _clip(data.decode("utf-8", "replace"))))
        elif kind == "audio":
            notes.append(_located(name, where, "Audio was saved. Vision does not transcribe audio."))
        else:
            notes.append(_located(name, where, "File was saved. Gemini does not read this type."))
    if (image_jobs or (sees and images)) and on_progress:
        vision_label = IMAGE_MODEL if image_jobs else (native_vision_model.strip() if sees and images else "")
        on_progress(
            {
                "phase": "reading",
                "images": len(image_jobs) if image_jobs else len(images),
                "read": 0,
                "files": len(stored),
                "model": vision_label,
                "native_vision": sees and bool(images),
            }
        )
    if image_jobs:
        workers = min(4, len(image_jobs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            notes.extend(pool.map(lambda job: _vision_note(job[0], job[1], job[2], IMAGE_MODEL, describe, vision), image_jobs))
    if vision["images"] > MAX_IMAGES:
        notes.append(f"{vision['images'] - MAX_IMAGES} images stayed on disk and were not read this turn.")
    vision["seal"] = _seal(vision)
    vision["error"] = " ".join(vision["errors"])[:500]
    text = (message or "").strip() or "Look at the attachments."
    extra = "\n\n".join(note for note in notes if note).strip()
    if extra:
        if sees and images:
            text = (
                f"{text}\n\nFiles were saved on the agent disk. "
                f"{len(images)} image(s) are attached for the chat model to read directly. "
                "Additional file notes:\n\n"
                f"{extra}"
            )
        else:
            text = (
                f"{text}\n\nFiles were saved on the agent disk. "
                "The notes below are from Gemini vision and apply when the chat model cannot see images. "
                "Do not claim the bytes never arrived.\n\n"
                f"{extra}"
            )
    elif sees and images:
        text = (
            f"{text}\n\nFiles were saved on the agent disk. "
            f"{len(images)} image(s) are attached for the chat model to read directly."
        )
    return text[:NOTE_LIMIT], images, vision


def describe_image(name: str, data: bytes, api_key: str, opener, model: str = IMAGE_MODEL) -> str:
    """One Gemini reading. The key stays in the header, never the URL or the log."""
    chosen = model if model in {IMAGE_MODEL, RICH_MODEL} else IMAGE_MODEL
    url = vision_url(chosen)
    if not api_key or api_key in url:
        raise AttachmentError("Gemini vision is not connected")
    mime = mime_for(name)
    print(f"vision call model={chosen} mime={mime} bytes={len(data)} file={Path(name).name}", file=sys.stderr)
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"Describe {name} in English, in one paragraph, "
                            "for a text model that cannot see the image. Say what appears. "
                            "Do not copy a password, token, or key."
                        )
                    },
                    {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode("ascii")}},
                ],
            }
        ]
    }
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with opener(request, timeout=90) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read().decode("utf-8", "replace")
            parsed = json.loads(body)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                detail = str(parsed["error"].get("message") or "")
        except Exception:
            detail = ""
        text = f"Gemini HTTP {exc.code} {detail}".replace(api_key, "")
        print(f"vision error model={chosen} mime={mime} bytes={len(data)} file={Path(name).name} {text[:160]}", file=sys.stderr)
        raise AttachmentError(text[:200] or "vision failed") from None
    except Exception as exc:
        text = str(exc).replace(api_key, "")
        print(f"vision error model={chosen} mime={mime} bytes={len(data)} file={Path(name).name} {text[:160]}", file=sys.stderr)
        raise AttachmentError(text[:160] or "vision failed") from None
    if api_key.encode() in raw:
        raw = raw.replace(api_key.encode(), b"")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AttachmentError("vision failed") from exc
    candidates = parsed.get("candidates") if isinstance(parsed, dict) else None
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else []
    text = parts[0].get("text") if parts and isinstance(parts[0], dict) else ""
    if not isinstance(text, str) or not text.strip():
        raise AttachmentError("vision failed")
    if api_key in text:
        text = text.replace(api_key, "")
    print(f"vision ok model={chosen} mime={mime} bytes={len(data)} file={Path(name).name}", file=sys.stderr)
    return text.strip()[:700]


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


def _expand(files: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    expanded: list[tuple[str, bytes]] = []
    for name, data in files:
        if Path(name).suffix.lower() == ".zip":
            expanded.extend(_zip_members(name, data))
        else:
            expanded.append((name, data))
    return expanded


def _zip_members(name: str, data: bytes) -> list[tuple[str, bytes]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [(name, data)]
    members: list[tuple[str, bytes]] = []
    stem = Path(name).stem or "zip"
    with archive:
        for info in archive.infolist():
            if info.is_dir() or info.file_size > MAX_UPLOAD_FILE_BYTES:
                continue
            member = Path(info.filename)
            if member.is_absolute() or ".." in member.parts:
                raise AttachmentError("zip member escapes the archive")
            label = member.name or info.filename
            members.append((f"{stem}/{label}", archive.read(info)))
    return members or [(name, data)]


def _store(home: Path, session: str, files: list[tuple[str, bytes]], owner: tuple[int, int] | None):
    stamp = time.strftime("%Y%m%d%H%M%S")
    folder = home / "attachments" / _safe_part(session) / stamp
    folder.mkdir(parents=True, exist_ok=True)
    stored = []
    for name, data in files:
        relative = Path(*[_safe_part(part) for part in Path(name).parts if part not in {"", ".", ".."}])
        if not relative.name:
            relative = Path("file")
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        stored.append((name, data, str(path), container_path(home, path)))
    for directory in (home / "attachments", folder.parent, folder):
        _share(directory, owner)
    for _name, _data, host_path, _container in stored:
        _share(Path(host_path), owner)
        if Path(host_path).parent != folder:
            _share(Path(host_path).parent, owner)
    return stored


def container_path(home: Path, path: Path) -> str:
    """Path inside the gateway container. /srv/hermes is mounted at /opt/data."""
    root = os.environ.get("HERMES_CONTAINER_HOME", "/opt/data")
    try:
        relative = path.resolve().relative_to(home.resolve())
    except ValueError:
        return str(path)
    return str(Path(root) / relative)


def _share(path: Path, owner: tuple[int, int] | None) -> None:
    try:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
        if owner is not None:
            os.chown(path, owner[0], owner[1])
    except OSError:
        return


def _kind(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in IMAGE_CHAT:
        return "image"
    if suffix in VIDEO_SUFFIXES:
        return "video"
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".docx":
        return "docx"
    if suffix == ".doc":
        return "doc"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    if suffix in TEXT_SUFFIXES:
        return "text"
    return "other"


def _call_describe(describe, name: str, data: bytes, model: str) -> str:
    try:
        return str(describe(name, data, model))
    except TypeError:
        return str(describe(name, data))


_VISION_LOCK = threading.Lock()


def _vision_note(name: str, data: bytes, where: str, model: str, describe, vision: dict) -> str:
    try:
        reading = _call_describe(describe, name, data, model).strip()
    except Exception as exc:
        detail = str(exc).strip()[:200] or type(exc).__name__
        with _VISION_LOCK:
            vision["errors"].append(f"{Path(name).name}: {detail}")
        return _located(name, where, f"Gemini vision failed ({model}): {detail}. The content was not read.")
    if not reading:
        with _VISION_LOCK:
            vision["errors"].append(f"{Path(name).name}: empty vision response")
        return _located(name, where, f"Gemini vision failed ({model}): empty response. The content was not read.")
    with _VISION_LOCK:
        vision["read"] += 1
        if model not in vision["models"]:
            vision["models"].append(model)
    return _located(name, where, f"Gemini reading {model}: {reading}")


def _video_note(name: str, data: bytes, where: str, describe, vision: dict) -> str:
    if len(data) > MAX_VIDEO_BYTES:
        vision["errors"].append(f"{Path(name).name}: vídeo acima de 8 MB")
        return _located(name, where, "Gemini vision did not read this video: it is over 8 MB.")
    return _vision_note(name, data, where, RICH_MODEL, describe, vision)


def _pdf_note(name: str, data: bytes, where: str, describe, vision: dict) -> str:
    extracted = _pdf_text(data)
    long = len(data) >= LONG_PDF_BYTES or len(extracted) > 2500 or not extracted
    if long:
        return _vision_note(name, data, where, RICH_MODEL, describe, vision)
    return _located(name, where, "Text extracted from the PDF, without a vision call:\n" + _clip(extracted))


def _located(name: str, where: str, body: str) -> str:
    path = f"\nCaminho no container: {where}" if where else ""
    return f"Arquivo {name}{path}\n{body}".strip()


def _seal(vision: dict) -> str:
    if vision["read"] and vision["models"]:
        return "lido por Gemini " + ", ".join(vision["models"])
    return ""


def _safe_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-")
    return cleaned[:80] or "file"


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
        return f"Zip {name} attached (invalid file)."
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
