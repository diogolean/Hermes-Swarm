"""Isolated Captain lanes. Commands run only inside the sandbox container."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b.")
DEFAULT_CONTAINER = "herdz-captain-sandbox"
DEFAULT_WORKSPACES = "/srv/hermes/captain-workspaces"
STALL_SECONDS = 180
_STATUS_FILE = ".captain-status.json"
_TASK_FILE = ".captain-task.md"


class CaptainError(ValueError):
    """A public Captain failure. The message has no secret."""

    def __init__(self, message: str, *, container_running: bool | None = None) -> None:
        super().__init__(message)
        self.container_running = container_running


def container_name() -> str:
    return (os.environ.get("HERDZ_CAPTAIN_CONTAINER") or DEFAULT_CONTAINER).strip() or DEFAULT_CONTAINER


def workspaces_root() -> Path:
    return Path(os.environ.get("HERDZ_CAPTAIN_WORKSPACES") or DEFAULT_WORKSPACES)


def check_name(value: str, label: str = "name") -> str:
    text = (value or "").strip()
    if not NAME_RE.fullmatch(text):
        raise CaptainError(f"{label} is invalid")
    return text


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run(argv: list[str], *, input_text: str | None = None, timeout: int = 20, runner=None) -> subprocess.CompletedProcess:
    run = runner or subprocess.run
    return run(argv, input=input_text, capture_output=True, text=True, timeout=timeout, check=False)


def container_running(*, runner=None) -> bool:
    try:
        done = _run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name()],
            runner=runner,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and (done.stdout or "").strip().lower() == "true"


def _require_container(*, runner=None) -> None:
    if not container_running(runner=runner):
        raise CaptainError("Sandbox is offline", container_running=False)


def _exec(args: list[str], *, input_text: str | None = None, runner=None) -> str:
    _require_container(runner=runner)
    argv = ["docker", "exec", "-u", "builder"]
    if input_text is not None:
        argv.append("-i")
    argv.append(container_name())
    argv.extend(args)
    try:
        done = _run(argv, input_text=input_text, runner=runner)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CaptainError("Sandbox command failed", container_running=True) from exc
    if done.returncode != 0:
        detail = strip_ansi((done.stderr or done.stdout or "Sandbox command failed").strip())
        raise CaptainError(detail[:180] or "Sandbox command failed", container_running=True)
    return done.stdout or ""


def _project_dir(project: str) -> Path:
    return workspaces_root() / check_name(project, "project")


def _read_meta(project: str) -> dict:
    path = _project_dir(project) / _STATUS_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(project: str, payload: dict, *, runner=None) -> None:
    body = json.dumps(payload, indent=2) + "\n"
    host = _project_dir(project)
    if host.is_dir():
        target = host / _STATUS_FILE
        target.write_text(body, encoding="utf-8")
        return
    _exec(["tee", f"/workspace/{project}/{_STATUS_FILE}"], input_text=body, runner=runner)


def preview_url(project: str) -> str:
    root = _project_dir(project)
    if (root / "index.html").is_file() or (root / "dist" / "index.html").is_file():
        return f"/api/captain/preview/{project}"
    return ""


def _lane_row(name: str, project: str, meta: dict | None = None) -> dict:
    meta = meta if meta is not None else _read_meta(project)
    status = str(meta.get("status") or "idle")
    updated = str(meta.get("updated_at") or "")
    stalled = False
    if status == "running" and updated:
        try:
            stamp = datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp()
            stalled = (time.time() - stamp) > STALL_SECONDS
        except ValueError:
            stalled = False
    return {
        "name": name,
        "project": project,
        "status": status,
        "started_at": str(meta.get("started_at") or ""),
        "updated_at": updated,
        "stalled": stalled,
        "prompt": str(meta.get("prompt") or "")[:240],
        "preview_url": preview_url(project),
        "agent": str(meta.get("agent") or ""),
    }


def _tmux_lanes(*, runner=None) -> list[str]:
    try:
        text = _exec(["tmux", "ls", "-F", "#{session_name}"], runner=runner)
    except CaptainError as exc:
        if "no server running" in str(exc).lower() or "error connecting" in str(exc).lower():
            return []
        raise
    names = []
    for line in text.splitlines():
        session = line.strip()
        if session.startswith("lane-"):
            lane = session[5:]
            if NAME_RE.fullmatch(lane):
                names.append(lane)
    return names


def list_lanes(*, runner=None) -> list[dict]:
    if not container_running(runner=runner):
        return []
    found = {name: name for name in _tmux_lanes(runner=runner)}
    root = workspaces_root()
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if path.is_dir() and NAME_RE.fullmatch(path.name) and (path / _STATUS_FILE).is_file():
                meta = _read_meta(path.name)
                lane = str(meta.get("name") or path.name)
                if NAME_RE.fullmatch(lane):
                    found.setdefault(lane, path.name)
    rows = []
    for name, project in found.items():
        rows.append(_lane_row(name, project if NAME_RE.fullmatch(project) else name))
    return rows


def captain_status(*, runner=None) -> dict:
    running = container_running(runner=runner)
    return {
        "container_running": running,
        "container": container_name(),
        "lanes": list_lanes(runner=runner) if running else [],
    }


def create_lane(name: str, project: str | None = None, prompt: str | None = None, agent: str | None = None, *, runner=None) -> dict:
    lane = check_name(name)
    folder = check_name(project or name, "project")
    _require_container(runner=runner)
    _exec(["mkdir", "-p", f"/workspace/{folder}"], runner=runner)
    sessions = _tmux_lanes(runner=runner)
    if lane not in sessions:
        _exec(["tmux", "new-session", "-d", "-s", f"lane-{lane}", "-c", f"/workspace/{folder}"], runner=runner)
    stamp = _now()
    summary = (prompt or "").strip()
    meta = {
        "name": lane,
        "project": folder,
        "status": "running" if summary else "idle",
        "started_at": stamp,
        "updated_at": stamp,
        "prompt": summary[:240],
        "agent": (agent or "").strip()[:48],
    }
    host = _project_dir(folder)
    host.mkdir(parents=True, exist_ok=True)
    if summary:
        task = f"# Captain task\n\n{summary}\n"
        _exec(["tee", f"/workspace/{folder}/{_TASK_FILE}"], input_text=task, runner=runner)
        command = f"/usr/local/bin/herdz-harness --project {folder} --task-file /workspace/{folder}/{_TASK_FILE}"
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "-l", "--", command], runner=runner)
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "Enter"], runner=runner)
    _write_meta(folder, meta, runner=runner)
    return _lane_row(lane, folder, meta)


def read_lane(name: str, lines: int = 120, *, runner=None) -> dict:
    lane = check_name(name)
    count = max(1, min(int(lines or 120), 400))
    _require_container(runner=runner)
    output = strip_ansi(_exec(["tmux", "capture-pane", "-p", "-J", "-S", f"-{count}", "-t", f"lane-{lane}"], runner=runner))
    meta = {}
    project = lane
    root = workspaces_root()
    if root.is_dir():
        for path in root.iterdir():
            if path.is_dir() and NAME_RE.fullmatch(path.name):
                row = _read_meta(path.name)
                if str(row.get("name") or path.name) == lane:
                    meta = row
                    project = path.name
                    break
    row = _lane_row(lane, project, meta or None)
    row["output"] = output
    return row


def send_input(name: str, text: str, enter: bool = True, *, runner=None) -> dict:
    lane = check_name(name)
    payload = text if isinstance(text, str) else ""
    if "\x00" in payload:
        raise CaptainError("input is invalid")
    _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "-l", "--", payload], runner=runner)
    if enter:
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "Enter"], runner=runner)
    return {"ok": True, "name": lane}


def stop_lane(name: str, *, runner=None) -> dict:
    lane = check_name(name)
    _require_container(runner=runner)
    try:
        _exec(["tmux", "kill-session", "-t", f"lane-{lane}"], runner=runner)
    except CaptainError as exc:
        if "can't find" not in str(exc).lower() and "no server" not in str(exc).lower():
            raise
    project = lane
    root = workspaces_root()
    if root.is_dir():
        for path in root.iterdir():
            if path.is_dir() and NAME_RE.fullmatch(path.name):
                meta = _read_meta(path.name)
                if str(meta.get("name") or path.name) == lane:
                    project = path.name
                    meta["status"] = "stopped"
                    meta["updated_at"] = _now()
                    _write_meta(project, meta, runner=runner)
                    break
    return {"ok": True, "name": lane, "status": "stopped"}


def resolve_preview_file(workspaces_root: Path | str, project: str, rel_path: str = "") -> Path:
    folder = check_name(project, "project")
    root = Path(workspaces_root).resolve()
    base = (root / folder).resolve()
    if base != root / folder or root not in base.parents and base != root:
        raise CaptainError("path is invalid")
    if not str(base).startswith(str(root) + os.sep) and base != root:
        raise CaptainError("path is invalid")
    dist = base / "dist"
    start = dist if (dist / "index.html").is_file() else base
    relative = (rel_path or "").lstrip("/")
    if relative in {"", "."}:
        relative = "index.html"
    if ".." in Path(relative).parts or relative.startswith("/"):
        raise CaptainError("path is invalid")
    target = (start / relative).resolve()
    if start not in target.parents and target != start:
        raise CaptainError("path is invalid")
    if not target.is_file():
        raise CaptainError("file not found")
    return target
