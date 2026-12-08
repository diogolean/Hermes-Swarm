"""Turn an uploaded zip or a Telegram cache file into a BUILD.md.

The gateway already downloads Telegram files. This module only reads those
files and sends the finished note back. It does not call getUpdates.
"""

from __future__ import annotations

import json
import time
from email import message_from_bytes
from email.policy import default
from pathlib import Path
from urllib.request import Request

from hermes_swarm.attachments import PANEL_UPLOAD_LIMIT
from hermes_swarm.ui_reverse import IMAGE_SUFFIXES, UiReverseError

UPLOAD_LIMIT = PANEL_UPLOAD_LIMIT
_MEDIA_SUFFIXES = IMAGE_SUFFIXES | {".zip"}
_CACHE_PARTS = (
    ("cache", "images"),
    ("cache", "documents"),
    ("image_cache",),
    ("document_cache",),
)


def cache_roots(home: Path) -> list[Path]:
    """Directories where Hermes stores inbound photos and documents."""
    bases = [home]
    profiles = home / "profiles"
    if profiles.is_dir():
        bases.extend(path for path in sorted(profiles.iterdir()) if path.is_dir())
    found: list[Path] = []
    for base in bases:
        for parts in _CACHE_PARTS:
            path = base.joinpath(*parts)
            if path.is_dir():
                found.append(path)
    return found


def fresh_media(folders: list[Path], since: float, suffixes: set[str] | None = None) -> list[Path]:
    """Files written at or after `since`. Names only, no directory escape."""
    allowed = suffixes or _MEDIA_SUFFIXES
    found: list[Path] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file() or path.suffix.lower() not in allowed:
                continue
            if path.stat().st_mtime + 0.001 < since:
                continue
            found.append(path)
    found.sort(key=lambda item: (item.stat().st_mtime, item.name))
    return found


def thread_messages(home: Path, thread_id: str, after_id: int) -> list[tuple[str, int, float, str]]:
    """User rows on one forum topic, across the root db and the profile db."""
    import sqlite3

    rows: list[tuple[str, int, float, str]] = []
    databases = [home / "state.db"]
    profiles = home / "profiles"
    if profiles.is_dir():
        databases.extend(path / "state.db" for path in sorted(profiles.iterdir()) if path.is_dir())
    for db in databases:
        if not db.is_file():
            continue
        try:
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                fetched = connection.execute(
                    "select m.id, ifnull(m.timestamp, 0), ifnull(m.content, '') "
                    "from messages m join sessions s on s.id = m.session_id "
                    "where s.thread_id = ? and m.role = 'user' and m.id > ? order by m.id",
                    (thread_id, after_id),
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            continue
        for row_id, stamp, content in fetched:
            rows.append((f"{db.parent.name}:{row_id}", int(row_id), float(stamp or 0), str(content or "")))
    return rows


def parse_upload(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    """Files from a browser multipart body or a raw zip."""
    if len(body) > UPLOAD_LIMIT:
        raise UiReverseError("upload is too large")
    if "multipart/form-data" not in content_type:
        if not body:
            raise UiReverseError("upload is empty")
        return [("screens.zip", body)]
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    message = message_from_bytes(header + body, policy=default)
    files: list[tuple[str, bytes]] = []
    for part in message.iter_parts():
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True) or b""
        safe = Path(filename).name
        suffix = Path(safe).suffix.lower()
        if suffix not in _MEDIA_SUFFIXES or not payload:
            continue
        files.append((safe, payload))
    if not files:
        raise UiReverseError("no screenshot or zip was attached")
    return files


def write_upload(files: list[tuple[str, bytes]], folder: Path) -> Path:
    """Store one zip, or a folder of images. The return value is the study input."""
    folder.mkdir(parents=True, exist_ok=True)
    if len(files) == 1 and files[0][0].lower().endswith(".zip"):
        target = folder / "upload.zip"
        target.write_bytes(files[0][1])
        target.chmod(0o600)
        return target
    image_dir = folder / "screens"
    image_dir.mkdir(mode=0o700, exist_ok=True)
    wrote = False
    for name, payload in files:
        if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        dest = image_dir / name
        dest.write_bytes(payload)
        dest.chmod(0o600)
        wrote = True
    if not wrote:
        raise UiReverseError("no screenshot or zip was attached")
    return image_dir


def load_upload_state(path: Path) -> dict:
    if not path.is_file():
        return {"message_ids": {}, "files": []}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"message_ids": {}, "files": []}
    if not isinstance(loaded, dict):
        return {"message_ids": {}, "files": []}
    ids = loaded.get("message_ids")
    files = loaded.get("files")
    return {
        "message_ids": ids if isinstance(ids, dict) else {},
        "files": [str(item) for item in files] if isinstance(files, list) else [],
    }


def save_upload_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def pending_bundle(
    home: Path,
    state: dict,
    *,
    thread_id: str = "24",
    now: float | None = None,
    wait_seconds: float = 20,
    suffixes: set[str] | None = None,
) -> tuple[list[Path], int] | None:
    """Pair new topic messages with cache files. None means wait for the download."""
    moment = time.time() if now is None else now
    last = int(state.get("message_ids", {}).get(thread_id) or 0)
    messages = thread_messages(home, thread_id, last)
    if not messages:
        return None
    newest = max(item[2] for item in messages) or moment
    newest_id = max(item[1] for item in messages)
    seen = set(state.get("files") or [])
    files = [path for path in fresh_media(cache_roots(home), newest - 15, suffixes) if str(path) not in seen]
    if files:
        return files, newest_id
    if moment - newest < wait_seconds:
        return None
    return [], newest_id


def stage_media(files: list[Path], folder: Path) -> Path:
    """One zip stays a zip. Several photos become a folder."""
    folder.mkdir(parents=True, exist_ok=True)
    zips = [path for path in files if path.suffix.lower() == ".zip"]
    images = [path for path in files if path.suffix.lower() in IMAGE_SUFFIXES]
    if len(zips) == 1 and not images:
        target = folder / "upload.zip"
        target.write_bytes(zips[0].read_bytes())
        target.chmod(0o600)
        return target
    for path in images:
        dest = folder / path.name
        dest.write_bytes(path.read_bytes())
        dest.chmod(0o600)
    if not images:
        raise UiReverseError("no screenshot or zip was attached")
    return folder


def send_build(token: str, chat_id: str, thread_id: str, build: Path, caption: str, *, opener) -> None:
    """Post BUILD.md into the forum topic. The bot token never leaves this function."""
    if not token or not chat_id or not thread_id.isdigit() or not build.is_file():
        raise UiReverseError("telegram delivery is not configured")
    boundary = "----hermesbuild"
    payload = build.read_bytes()
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="message_thread_id"\r\n\r\n{thread_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption[:200]}\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="document"; filename="BUILD.md"\r\n'
        "Content-Type: text/markdown\r\n\r\n"
    ).encode()
    body = head + payload + f"\r\n--{boundary}--\r\n".encode()
    request = Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
    except Exception as exc:
        text = str(exc)
        if token and token in text:
            text = "telegram send failed"
        raise UiReverseError(text[:160] or "telegram send failed") from None
    if token.encode() in raw:
        raw = raw.replace(token.encode(), b"")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise UiReverseError("telegram send failed") from exc
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        raise UiReverseError("telegram send rejected")
