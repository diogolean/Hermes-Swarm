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
    owners = _media_owners(Path(home))
    found: list[tuple[float, str, str]] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        if "batches" in path.parts or "live" in path.parts or "inputs" in path.parts or "refs" in path.parts:
            continue
        try:
            mtime = path.stat().st_mtime
            if mtime + 1 < since:
                continue
            relative = path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        if not _owned_by(relative, agent, owners):
            continue
        marker = "herdz-video" if path.suffix.lower() in {".mp4", ".webm"} else "herdz-image"
        if f"[[{marker}:{relative}]]" in text or f"[[herdz-image:{relative}]]" in text or f"[[civitai-image:{relative.split('/', 1)[-1]}]]" in text:
            continue
        found.append((mtime, relative, f"[[{marker}:{relative}]]"))
    if not found:
        return text
    # No cap: every image/video saved during this turn is attached (batches of 40, 100, 250...).
    found.sort(key=lambda item: (item[0], item[1]))
    fresh: list[str] = []
    for _mtime, _relative, line in found:
        if line not in fresh:
            fresh.append(line)
    lines = [text.rstrip(), ""]
    lines.extend(fresh)
    return "\n".join(lines).strip()


_AGENT_MEDIA_FOLDERS = {"civitai": "civitai-expert", "runpod": "runpod-expert"}


def _media_owners(home: Path) -> dict[str, str]:
    """Map each relative media path to the agent that saved it (from media/index.jsonl)."""
    owners: dict[str, str] = {}
    index = Path(home) / "media" / "index.jsonl"
    if not index.is_file():
        return owners
    try:
        rows = index.read_text(encoding="utf-8").splitlines()
    except OSError:
        return owners
    for line in rows:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("path") and row.get("agent"):
            owners[str(row["path"]).replace("\\", "/").lstrip("/")] = str(row["agent"])
    return owners


def _owned_by(relative: str, agent: str, owners: dict[str, str]) -> bool:
    """Only attach media saved by this agent, so RunPod images never leak into a Civitai reply (or vice versa)."""
    owner = owners.get(relative)
    if owner:
        return owner == agent
    top = relative.split("/", 1)[0]
    folder_owner = _AGENT_MEDIA_FOLDERS.get(top)
    if folder_owner:
        return agent == folder_owner
    return True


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


_LIVE_FINAL_STATUSES = {"done", "stopped", "error", "failed", "cancelled", "canceled"}


def _stopped_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "media-stopped.json"


def _read_stopped(home: Path) -> dict:
    path = _stopped_path(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def mark_agent_stopped(home: Path, agent: str) -> None:
    """Remember that the operator pressed Stop for this bot (late progress events are then dropped)."""
    if not agent or not _token(agent):
        return
    data = _read_stopped(home)
    data[agent] = time.time_ns()
    path = _stopped_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def clear_agent_stopped(home: Path, agent: str) -> None:
    data = _read_stopped(home)
    if agent not in data:
        return
    data.pop(agent, None)
    path = _stopped_path(home)
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def publish_stopped(home: Path, agent: str) -> dict:
    """Publish a final 'stopped' progress event and suppress later progress from the cancelled run."""
    if _captain(agent) or not _token(agent):
        return {}
    event = publish_chat(
        Path(home), agent, "", kind="progress",
        fields={"status": "stopped", "label": "Stopped"},
    )
    mark_agent_stopped(Path(home), agent)
    return event


def publish_chat(home: Path, agent: str, text: str, *, kind: str, key: str = "", fields: dict | None = None) -> dict:
    """Record a live chat event. Persisted notes survive a reload. Captain is skipped."""
    if _captain(agent) or not _token(agent):
        return {}
    stopped_at = int(_read_stopped(home).get(agent) or 0)
    if stopped_at and kind == "progress":
        status = str((fields or {}).get("status") or "").lower()
        label = str((fields or {}).get("label") or "")
        is_final = status in _LIVE_FINAL_STATUSES or bool(re.search(r"\b(done|stopped|failed)\b", label, re.IGNORECASE))
        if not is_final:
            # The cancelled generation is still winding down: do not revive the "Synthesizing" card.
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
    rows = drop_deleted_events(Path(home), agent, rows)
    return latest, rows


def drop_deleted_events(home: Path, agent: str, rows: list[dict]) -> list[dict]:
    """Hide live chat events whose persisted message (or media) was deleted by the user."""
    ids = [str(r.get("message_id") or "") for r in rows if str(r.get("message_id") or "").isdigit()]
    if not ids:
        return rows
    try:
        import sqlite3
        from hermes_swarm.bot_agents import Agent, load_store
        from hermes_swarm.hermes_transcript import db_for_profile, resolve_chat_target

        store = Path(home) / "swarm-bot" / "agents.json"
        found = load_store(store).get(agent) if store.is_file() else None
        record = found or Agent(id=agent, name=agent, description="", instructions="")
        profile, _session = resolve_chat_target(home, record)
        db = Path(db_for_profile(home, profile))
        if not db.is_file():
            return rows
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as con:
            cols = {r[1] for r in con.execute("pragma table_info(messages)")}
            if "active" not in cols:
                return rows
            marks = ",".join("?" for _ in ids)
            state = {
                str(mid): (int(active if active is not None else 1), str(content or ""))
                for mid, active, content in con.execute(
                    f"select id, active, content from messages where id in ({marks})", tuple(int(i) for i in ids)
                )
            }
    except Exception:
        return rows
    kept = []
    for r in rows:
        mid = str(r.get("message_id") or "")
        if mid in state:
            active, content = state[mid]
            if active == 0:
                continue
            text = str(r.get("text") or "")
            marker = next((ln.strip() for ln in text.splitlines() if ln.strip().startswith("[[herdz-")), "")
            if marker and marker not in content and "](herdz-" not in content:
                # media reference was removed from the stored message after the user deleted that media
                if "[[herdz-" in text:
                    continue
        kept.append(r)
    return kept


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
