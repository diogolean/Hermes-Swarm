"""Saved images under the Hermes media directory.

Zip and download stay inside ``home/media``. Paths that leave that directory
are refused. Captain profiles are not scanned.
"""

from __future__ import annotations

import io
import json
import re
import time
import zipfile
from pathlib import Path

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VIDEO_SUFFIXES = {".mp4", ".webm", ".webp"}
MEDIA_SUFFIXES = IMAGE_SUFFIXES | VIDEO_SUFFIXES
_BATCH_ID = re.compile(r"^[a-f0-9]{8,32}$")
_SAFE_QUERY = re.compile(r"^[A-Za-z0-9=&_.-]{0,200}$")


class MediaError(ValueError):
    """A public media-library failure. No paths outside the media directory."""


def resolve_media(home: Path, name: str) -> Path:
    relative = (name or "").strip().lstrip("/")
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts or path.suffix.lower() not in MEDIA_SUFFIXES:
        raise MediaError("image not found")
    root = (Path(home) / "media").resolve()
    target = (root / path).resolve()
    if root not in target.parents or not target.is_file():
        raise MediaError("image not found")
    return target


def remember_image(home: Path, relative: str, *, agent: str, batch: str = "", buzz: str = "") -> None:
    if _captain(agent):
        return
    row = {
        "path": relative.replace("\\", "/"),
        "agent": agent,
        "batch": batch,
        "date": _date_of(relative),
        "buzz": str(buzz or ""),
    }
    path = Path(home) / "media" / "index.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=True) + "\n")


def list_images(home: Path, *, agent: str = "", day: str = "", batch: str = "") -> list[dict]:
    found = []
    index = Path(home) / "media" / "index.jsonl"
    if not index.is_file():
        return []
    for line in index.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if agent and str(row.get("agent") or "") != agent:
            continue
        if day and str(row.get("date") or "") != day:
            continue
        if batch and str(row.get("batch") or "") != batch:
            continue
        relative = str(row.get("path") or "")
        try:
            resolve_media(home, relative)
        except MediaError:
            continue
        found.append(row)
    return found


def zip_images(home: Path, *, agent: str = "", day: str = "", batch: str = "", files: list[str] | None = None) -> tuple[bytes, str]:
    chosen: list[tuple[str, Path]] = []
    if files:
        if len(files) > 40:
            raise MediaError("too many images")
        for name in files:
            target = resolve_media(home, name)
            arcname = name.replace("\\", "/").lstrip("/")
            if ".." in Path(arcname).parts:
                raise MediaError("image not found")
            chosen.append((arcname, target))
    else:
        for row in list_images(home, agent=agent, day=day, batch=batch):
            relative = str(row.get("path") or "")
            chosen.append((relative, resolve_media(home, relative)))
    if not chosen:
        raise MediaError("no images to download")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        used: set[str] = set()
        for arcname, target in chosen:
            if arcname in used:
                continue
            used.add(arcname)
            archive.write(target, arcname=arcname)
    label = "selection" if files else (batch or day or agent or "images")
    return buffer.getvalue(), f"herdz-{label}.zip"


def attach_new_images(home: Path | None, agent: str, reply: str, *, since: float) -> str:
    """Append chat markers for images saved during this turn."""
    if home is None or since <= 0 or _captain(agent):
        return reply
    text = reply or ""
    _import_generated(Path(home), agent, since, text)
    root = Path(home) / "media"
    if not root.is_dir():
        return text
    fresh: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        if "batches" in path.parts or "live" in path.parts:
            continue
        try:
            if path.stat().st_mtime + 1 < since:
                continue
            relative = path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        marker = "herdz-video" if path.suffix.lower() in {".mp4", ".webm"} else "herdz-image"
        if f"[[{marker}:{relative}]]" in text or f"[[herdz-image:{relative}]]" in text or f"[[civitai-image:{relative.split('/', 1)[-1]}]]" in text:
            continue
        fresh.append(f"[[{marker}:{relative}]]")
    if not fresh:
        return text
    lines = [text.rstrip(), ""]
    lines.extend(fresh[:12])
    return "\n".join(lines).strip()


def _import_generated(home: Path, agent: str, since: float, reply: str) -> None:
    folder = home / "attachments" / f"generated-{agent}"
    if not folder.is_dir():
        return
    day = time.strftime("%Y-%m-%d")
    for path in folder.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        try:
            if path.stat().st_mtime + 1 < since or path.name in reply:
                continue
            if any((home / "media").rglob(path.name)):
                continue
            relative = f"generated/{day}/{path.name}"
            target = home / "media" / relative
            if not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
            remember_image(home, relative, agent=agent)
        except OSError:
            continue


def write_batch(home: Path, payload: dict) -> None:
    batch_id = str(payload.get("id") or "")
    if not _BATCH_ID.fullmatch(batch_id):
        raise MediaError("batch id is invalid")
    path = _batch_path(home, batch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
    temporary.replace(path)


def read_batch(home: Path, batch_id: str) -> dict:
    if not _BATCH_ID.fullmatch(batch_id or ""):
        raise MediaError("batch not found")
    path = _batch_path(home, batch_id)
    if not path.is_file():
        raise MediaError("batch not found")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MediaError("batch not found") from exc
    if not isinstance(payload, dict):
        raise MediaError("batch not found")
    return {
        "id": batch_id,
        "status": str(payload.get("status") or ""),
        "done": int(payload.get("done") or 0),
        "total": int(payload.get("total") or 0),
        "buzz": str(payload.get("buzz") or ""),
        "buzz_cap": str(payload.get("buzz_cap") or ""),
        "files": [str(item) for item in payload.get("files") or [] if isinstance(item, str)],
        "error": str(payload.get("error") or "")[:200],
    }


def publish_chat(home: Path, agent: str, text: str, *, kind: str, key: str = "", fields: dict | None = None) -> dict:
    """Record a live chat event. Persisted notes survive a reload. Captain is skipped."""
    if _captain(agent) or not _token(agent):
        return {}
    message_id = ""
    if key and text.strip():
        message_id = _save_note(Path(home), agent, text.strip(), key)
    event = {
        "seq": time.time_ns(),
        "agent": agent,
        "kind": kind if kind in {"image", "progress", "batch"} else "progress",
        "text": text.strip(),
        "message_id": message_id,
        "persisted": bool(message_id),
    }
    if fields:
        for name in ("batch", "done", "total", "buzz", "status", "label", "started_at", "stage", "model"):
            if name in fields:
                event[name] = fields[name]
    _append_live(Path(home), agent, event)
    return event


def read_live(home: Path, agent: str, since: int = 0, *, backlog: bool = True) -> tuple[int, list[dict]]:
    if _captain(agent) or not _token(agent):
        return since, []
    path = _live_path(home, agent)
    latest = since
    rows: list[dict] = []
    if not path.is_file():
        return latest, rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or str(row.get("agent") or "") != agent:
            continue
        seq = int(row.get("seq") or 0)
        latest = max(latest, seq)
        if backlog and seq > since:
            rows.append(row)
    if not backlog:
        return latest, []
    return latest, rows


def _save_note(home: Path, agent: str, text: str, key: str) -> str:
    try:
        from hermes_swarm.bot_agents import Agent, load_store
        from hermes_swarm.hermes_transcript import append_assistant_note, db_for_profile, resolve_chat_target
    except ImportError:
        return ""
    try:
        store = home / "swarm-bot" / "agents.json"
        found = load_store(store).get(agent) if store.is_file() else None
        record = found or Agent(id=agent, name=agent, description="", instructions="")
        profile, session_id = resolve_chat_target(home, record)
        database = db_for_profile(home, profile)
        return append_assistant_note(database, session_id, text, key=key)
    except Exception:
        return ""


def _append_live(home: Path, agent: str, event: dict) -> None:
    path = _live_path(home, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=True) + "\n")


def _live_path(home: Path, agent: str) -> Path:
    return Path(home) / "media" / "live" / f"{agent}.jsonl"


def zip_marker(*, agent: str = "", day: str = "", batch: str = "") -> str:
    parts = []
    if agent and _token(agent):
        parts.append(f"agent={agent}")
    if day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        parts.append(f"date={day}")
    if batch and _BATCH_ID.fullmatch(batch):
        parts.append(f"batch={batch}")
    if not parts:
        raise MediaError("say which images to zip")
    return "[[herdz-zip:" + "&".join(parts) + "]]"


def parse_zip_query(raw: str) -> dict[str, str]:
    if not _SAFE_QUERY.fullmatch(raw or ""):
        raise MediaError("zip link is invalid")
    found = {"agent": "", "date": "", "batch": ""}
    for part in (raw or "").split("&"):
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key == "date":
            key = "day"
        if key == "day" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            found["date"] = value
        elif key == "agent" and _token(value):
            found["agent"] = value
        elif key == "batch" and _BATCH_ID.fullmatch(value):
            found["batch"] = value
    return found


def _batch_path(home: Path, batch_id: str) -> Path:
    return Path(home) / "media" / "civitai" / "batches" / f"{batch_id}.json"


def _date_of(relative: str) -> str:
    parts = Path(relative).parts
    for part in parts:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", part):
            return part
    return time.strftime("%Y-%m-%d")


def _token(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,48}", value or ""))


def _captain(agent: str) -> bool:
    try:
        from hermes_swarm.hermes_skills import is_captain
    except ImportError:
        folded = (agent or "").strip().lower()
        return folded == "captain-first-mate" or "captain" in folded or "first-mate" in folded or "firstmate" in folded
    return is_captain(agent)
