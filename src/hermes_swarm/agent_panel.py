"""The right-hand agent panel reads the Hermes profile, not a second database.

Cron jobs stay in cron/jobs.json. Memory stays in memories/MEMORY.md.
Attachments stay where the chat already saved them.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from hermes_swarm.bot_agents import Agent
from hermes_swarm.hermes_transcript import read_transcript, resolve_chat_target, db_for_profile
from hermes_swarm.native_settings import NativeSettingsError, profile_root, view
from hermes_swarm.agent_models import public_agent_models
from hermes_swarm.config_guard import recent_repairs
from hermes_swarm.run_log import list_runs

_CRON = re.compile(r"^(\S+\s+){4}\S+$")
_MEDIA = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".m4a"}
_HIDDEN = {"deliver", "origin", "script", "base_url", "failure_deliver", "workdir", "monitor_script", "monitor_url"}


class AgentPanelError(ValueError):
    """The panel cannot change this profile file."""


def data_root(home: Path, agent_id: str) -> Path:
    """Default profile data lives in the Hermes home. Every other agent has a profile directory."""
    if agent_id in {"", "general", "default"}:
        return home
    return profile_root(home, agent_id)


def cron_path(home: Path, agent_id: str) -> Path:
    return data_root(home, agent_id) / "cron" / "jobs.json"


def memory_path(home: Path, agent_id: str) -> Path:
    return data_root(home, agent_id) / "memories" / "MEMORY.md"


def panel_view(home: Path, agent: Agent) -> dict:
    settings = {}
    try:
        settings = view(home, agent.id)
    except NativeSettingsError:
        settings = {}
    _profile, session_id = resolve_chat_target(home, agent)
    messages = read_transcript(db_for_profile(home, _profile), session_id, limit=12)
    return {
        "agent": agent.id,
        "name": agent.name,
        "description": agent.description,
        "instructions": agent.instructions,
        "memory_enabled": bool(settings.get("memory_enabled")),
        "memory": _read_memory(home, agent.id),
        "skills": settings.get("skills") or [],
        "mcp": [_public_mcp(item) for item in settings.get("mcp") or []],
        "toolsets": settings.get("toolsets") or {"enabled": [], "disabled": []},
        "activity": [{"role": item["role"], "text": item["text"][:280]} for item in messages[-12:]],
        "run_logs": list_runs(home, agent.id, limit=16),
        "library": library_files(home, agent.id, session_id),
        "jobs": [_public_job(job) for job in _jobs(home, agent.id)],
        "models": public_agent_models(home, agent.id),
        "config_repairs": recent_repairs(home, agent.id, limit=5),
    }


def library_files(home: Path, agent_id: str, session_id: str) -> list[dict]:
    found: list[dict] = []
    seen_paths: set[str] = set()
    root = home / "attachments"
    if root.is_dir():
        needles = {part for part in (agent_id, session_id, f"swarm-{agent_id}", f"panel-{agent_id}") if part}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if not any(needle and needle in relative for needle in needles):
                continue
            stamp = int(path.stat().st_mtime)
            seen_paths.add(f"att:{relative}")
            found.append(
                {
                    "name": path.name,
                    "kind": "media" if path.suffix.lower() in _MEDIA else "file",
                    "mtime": stamp,
                    "size": path.stat().st_size,
                    "path": relative,
                    "direction": _library_direction(relative),
                    "url": f"/api/agent-panel/file?agent={quote(agent_id)}&path={quote(relative, safe='')}",
                }
            )
    try:
        from hermes_swarm.media_library import MediaError, list_images, resolve_media

        for row in list_images(home, agent=agent_id):
            relative = str(row.get("path") or "").strip()
            if not relative or f"media:{relative}" in seen_paths:
                continue
            try:
                target = resolve_media(home, relative)
                stat = target.stat()
            except (MediaError, OSError):
                continue
            seen_paths.add(f"media:{relative}")
            found.append(
                {
                    "name": target.name,
                    "kind": "media" if target.suffix.lower() in _MEDIA else "file",
                    "mtime": int(stat.st_mtime),
                    "size": stat.st_size,
                    "path": relative,
                    "batch": str(row.get("batch") or ""),
                    "direction": "output",
                    "url": f"/api/media/file?name={quote(relative, safe='/')}",
                }
            )
    except Exception:
        pass
    found.sort(key=lambda item: item["mtime"], reverse=True)
    return found[:240]


def _library_direction(relative: str) -> str:
    """Inbound uploads vs files written under agent output folders."""
    low = relative.lower()
    if any(token in low for token in ("/out/", "/output/", "/outputs/", "skillui-out", "panel-latest", "/generated/", "/exports/")):
        return "output"
    return "inbound"


def resolve_library_download(home: Path, agent_id: str, relative: str) -> Path:
    if not relative or ".." in Path(relative).parts:
        raise AgentPanelError("invalid file path")
    root = (home / "attachments").resolve()
    if not root.is_dir():
        raise AgentPanelError("file not found")
    target = (root / relative).resolve()
    if root not in target.parents or not target.is_file():
        raise AgentPanelError("file not found")
    rel = target.relative_to(root).as_posix()
    needles = {part for part in (agent_id, f"panel-{agent_id}", f"swarm-{agent_id}") if part}
    if not any(needle in rel for needle in needles):
        raise AgentPanelError("file not found")
    return target


def create_job(home: Path, agent_id: str, name: str, schedule: str, prompt: str) -> dict:
    label = name.strip() or prompt.strip()[:48]
    text = prompt.strip()
    when = schedule.strip()
    if not label or not text or not _CRON.match(when):
        raise AgentPanelError("a job needs a name, a prompt, and a 5-field cron schedule")
    job = {
        "id": uuid.uuid4().hex[:12],
        "name": label[:80],
        "prompt": text[:4000],
        "schedule": {"kind": "cron", "expr": when, "display": when},
        "schedule_display": when,
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "created_at": _now(),
        "next_run_at": _now(),
        "last_run_at": None,
        "last_status": None,
        "deliver": "local",
    }
    payload = _load(home, agent_id)
    payload["jobs"].append(job)
    _save(home, agent_id, payload)
    return _public_job(job)


def update_job(home: Path, agent_id: str, job_id: str, action: str, fields: dict | None = None) -> dict:
    payload = _load(home, agent_id)
    jobs = payload["jobs"]
    index = next((i for i, job in enumerate(jobs) if str(job.get("id")) == job_id), None)
    if index is None:
        raise AgentPanelError("job not found")
    job = jobs[index]
    if not isinstance(job, dict):
        raise AgentPanelError("job not found")
    fields = fields or {}
    if action == "delete":
        if str(fields.get("confirm") or "").strip() != str(job.get("name") or ""):
            raise AgentPanelError("type the job name to delete it")
        jobs.pop(index)
        _save(home, agent_id, payload)
        return {"deleted": job_id}
    if action == "pause":
        job["enabled"] = False
        job["state"] = "paused"
        job["paused_at"] = _now()
        job["paused_reason"] = "paused in the panel"
    elif action == "resume":
        job["enabled"] = True
        job["state"] = "scheduled"
        job["paused_at"] = None
        job["paused_reason"] = None
        if not job.get("next_run_at"):
            job["next_run_at"] = _now()
    elif action == "run":
        job["enabled"] = True
        job["state"] = "scheduled"
        job["paused_at"] = None
        job["paused_reason"] = None
        job["next_run_at"] = _now()
    elif action == "save":
        if fields.get("name"):
            job["name"] = str(fields["name"]).strip()[:80]
        if "prompt" in fields:
            job["prompt"] = str(fields.get("prompt") or "").strip()[:4000]
        if fields.get("schedule"):
            _apply_schedule(job, str(fields["schedule"]))
    else:
        raise AgentPanelError("invalid job action")
    jobs[index] = job
    _save(home, agent_id, payload)
    return _public_job(job)


def save_memory_note(home: Path, agent_id: str, text: str) -> str:
    path = memory_path(home, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = text[:20000]
    path.write_text(body if body.endswith("\n") or not body else body + "\n", encoding="utf-8")
    path.chmod(0o644)
    return path.read_text(encoding="utf-8")


def _jobs(home: Path, agent_id: str) -> list[dict]:
    return [job for job in _load(home, agent_id)["jobs"] if isinstance(job, dict)]


def _load(home: Path, agent_id: str) -> dict:
    path = cron_path(home, agent_id)
    if not path.is_file():
        return {"jobs": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AgentPanelError("cron/jobs.json is unreadable") from exc
    if isinstance(raw, list):
        return {"jobs": raw}
    if not isinstance(raw, dict):
        raise AgentPanelError("cron/jobs.json is unreadable")
    jobs = raw.get("jobs")
    raw["jobs"] = jobs if isinstance(jobs, list) else []
    return raw


def _save(home: Path, agent_id: str, payload: dict) -> None:
    path = cron_path(home, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    path.chmod(0o644)


def _apply_schedule(job: dict, text: str) -> None:
    when = text.strip()
    if not when:
        return
    job["schedule_display"] = when
    current = job.get("schedule")
    if isinstance(current, dict) and _CRON.match(when):
        current = dict(current)
        current["kind"] = "cron"
        current["expr"] = when
        current["display"] = when
        job["schedule"] = current
    elif isinstance(current, dict):
        current = dict(current)
        current["display"] = when
        job["schedule"] = current
    elif _CRON.match(when):
        job["schedule"] = {"kind": "cron", "expr": when, "display": when}


def _public_job(job: dict) -> dict:
    schedule = job.get("schedule_display") or ""
    if not schedule:
        raw = job.get("schedule")
        if isinstance(raw, dict):
            schedule = str(raw.get("display") or raw.get("expr") or "")
        elif isinstance(raw, str):
            schedule = raw
    return {
        "id": str(job.get("id") or ""),
        "name": str(job.get("name") or ""),
        "prompt": str(job.get("prompt") or "")[:4000],
        "schedule": schedule,
        "enabled": bool(job.get("enabled", True)),
        "state": str(job.get("state") or ""),
        "last_status": str(job.get("last_status") or ""),
        "last_run_at": str(job.get("last_run_at") or ""),
        "next_run_at": str(job.get("next_run_at") or ""),
    }


def _public_mcp(item: dict) -> dict:
    url = str(item.get("url") or "")
    host = url.split("?", 1)[0]
    return {"name": str(item.get("name") or ""), "url": host}


def _read_memory(home: Path, agent_id: str) -> str:
    path = memory_path(home, agent_id)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")[:20000]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
