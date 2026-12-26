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
LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,82}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b.")
DEFAULT_CONTAINER = "herdz-captain-sandbox"
DEFAULT_WORKSPACES = "/srv/hermes/captain-workspaces"
STALL_SECONDS = 180
_STATUS_FILE = ".captain-status.json"
_META_FILE = ".captain-meta.json"
_TASK_FILE = ".captain-task.md"
_GROUPS_FILE = ".captain-groups.json"
_STATE_FILE = ".captain-state.json"
_SKIP_AGENT = "captain-first-mate"
_CAPTAIN_SESSION = "captain-main"
_GLOBAL_SESSION = "global-cmd"
SESSION_RE = re.compile(r"^(captain-main|global-cmd|agent-[a-z0-9][a-z0-9_-]{0,40}|lane-[a-z0-9][a-z0-9_-]{0,82})$")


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


def check_lane(value: str, label: str = "name") -> str:
    text = (value or "").strip()
    if not LANE_RE.fullmatch(text):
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
    return workspaces_root() / check_lane(project, "project")


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_meta(project: str) -> dict:
    folder = _project_dir(project)
    merged = _read_json(folder / _META_FILE)
    status = _read_json(folder / _STATUS_FILE)
    merged.update({key: value for key, value in status.items() if value not in (None, "")})
    for key in ("name", "prompt", "agent", "swarm_id", "mode", "project"):
        kept = _read_json(folder / _META_FILE).get(key)
        if kept not in (None, ""):
            merged[key] = kept
    return merged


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
        return f"/api/captain/preview/{project}/"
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
        "swarm_id": str(meta.get("swarm_id") or ""),
        "mode": str(meta.get("mode") or ""),
        "turn": int(meta.get("turn") or 0),
        "max_turns": int(meta.get("max_turns") or 0),
        "last_step": str(meta.get("last_step") or meta.get("summary") or "")[:240],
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
            if LANE_RE.fullmatch(lane):
                names.append(lane)
    return names


def list_lanes(*, runner=None) -> list[dict]:
    if not container_running(runner=runner):
        return []
    found = {name: name for name in _tmux_lanes(runner=runner)}
    root = workspaces_root()
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if path.is_dir() and LANE_RE.fullmatch(path.name) and ((path / _STATUS_FILE).is_file() or (path / _META_FILE).is_file()):
                meta = _read_meta(path.name)
                lane = str(meta.get("name") or path.name)
                if LANE_RE.fullmatch(lane):
                    found.setdefault(lane, path.name)
    rows = []
    for name, project in found.items():
        rows.append(_lane_row(name, project if NAME_RE.fullmatch(project) else name))
    return rows


def _state_path() -> Path:
    return workspaces_root() / _STATE_FILE


def captain_running() -> bool:
    return bool(_read_json(_state_path()).get("running"))


def _save_captain_state(running: bool) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"running": bool(running)}, indent=2) + "\n", encoding="utf-8")


def check_session(value: str) -> str:
    text = (value or "").strip()
    if not SESSION_RE.fullmatch(text):
        raise CaptainError("session is invalid")
    if text == f"agent-{_SKIP_AGENT}" or text.endswith(f"-{_SKIP_AGENT}"):
        raise CaptainError("agent is not available")
    return text


def agent_session_name(agent: str) -> str:
    name = check_name(agent, "agent")
    if name == _SKIP_AGENT:
        raise CaptainError("agent is not available")
    return check_session(f"agent-{name}")


def _tmux_sessions(*, runner=None) -> list[str]:
    try:
        text = _exec(["tmux", "ls", "-F", "#{session_name}"], runner=runner)
    except CaptainError as exc:
        if "no server running" in str(exc).lower() or "error connecting" in str(exc).lower():
            return []
        raise
    names = []
    for line in text.splitlines():
        session = line.strip()
        if SESSION_RE.fullmatch(session) or session.startswith("lane-"):
            names.append(session)
    return names


def ensure_session(session: str, *, cwd: str = "/workspace", runner=None) -> str:
    name = check_session(session)
    _require_container(runner=runner)
    if name not in _tmux_sessions(runner=runner):
        folder = "/workspace"
        if name.startswith("lane-"):
            folder = f"/workspace/{name[5:]}"
            _exec(["mkdir", "-p", folder], runner=runner)
        _exec(["tmux", "new-session", "-d", "-s", name, "-c", cwd or folder], runner=runner)
    return name


def _term_log_path(session: str) -> Path:
    return workspaces_root() / f".captain-term-{session}.log"


def _append_term_log(session: str, text: str) -> None:
    path = _term_log_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text.rstrip() + "\n")


def _term_log(session: str) -> str:
    path = _term_log_path(session)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def read_session(session: str, lines: int = 120, *, runner=None) -> dict:
    name = check_session(session)
    count = max(1, min(int(lines or 120), 400))
    _require_container(runner=runner)
    output = ""
    if name in _tmux_sessions(runner=runner):
        output = strip_ansi(_exec(["tmux", "capture-pane", "-p", "-J", "-S", f"-{count}", "-t", name], runner=runner))
    note = _term_log(name).strip()
    if note:
        output = (output.rstrip() + "\n" + note).strip() + "\n"
    return {"session": name, "output": output}


_TMUX_KEYS = {
    "Enter", "BSpace", "Tab", "Escape", "Up", "Down", "Left", "Right",
    "Home", "End", "PPage", "NPage", "DC",
    "C-c", "C-d", "C-l", "C-u", "C-a", "C-e", "C-k", "C-w",
}


def send_keys(session: str, *, text: str = "", key: str = "", enter: bool = False, runner=None) -> dict:
    name = ensure_session(session, runner=runner)
    if key:
        if key not in _TMUX_KEYS:
            raise CaptainError("key is invalid")
        _exec(["tmux", "send-keys", "-t", name, key], runner=runner)
    payload = text if isinstance(text, str) else ""
    if "\x00" in payload:
        raise CaptainError("input is invalid")
    if payload:
        _exec(["tmux", "send-keys", "-t", name, "-l", "--", payload], runner=runner)
    if enter:
        _exec(["tmux", "send-keys", "-t", name, "Enter"], runner=runner)
    return {"ok": True, "session": name}


def send_session(session: str, text: str, enter: bool = True, *, runner=None) -> dict:
    name = ensure_session(session, runner=runner)
    payload = text if isinstance(text, str) else ""
    if "\x00" in payload:
        raise CaptainError("input is invalid")
    _exec(["tmux", "send-keys", "-t", name, "-l", "--", payload], runner=runner)
    if enter:
        _exec(["tmux", "send-keys", "-t", name, "Enter"], runner=runner)
    return {"ok": True, "session": name}


def _pane_command(session: str, *, runner=None) -> str:
    try:
        out = _exec(["tmux", "list-panes", "-t", session, "-F", "#{pane_current_command}"], runner=runner)
    except CaptainError:
        return ""
    lines = [line.strip().lower() for line in out.splitlines() if line.strip()]
    return lines[0] if lines else ""


def start_captain(*, runner=None) -> dict:
    _require_container(runner=runner)
    ensure_session(_CAPTAIN_SESSION, runner=runner)
    cmd = _pane_command(_CAPTAIN_SESSION, runner=runner)
    if cmd in {"", "bash", "sh", "zsh", "dash"}:
        _exec(["tmux", "send-keys", "-t", _CAPTAIN_SESSION, "-l", "--", "/usr/local/bin/captain"], runner=runner)
        _exec(["tmux", "send-keys", "-t", _CAPTAIN_SESSION, "Enter"], runner=runner)
    _save_captain_state(True)
    return captain_status(runner=runner)


def stop_captain(*, runner=None) -> dict:
    if container_running(runner=runner):
        try:
            _exec(["tmux", "kill-session", "-t", _CAPTAIN_SESSION], runner=runner)
        except CaptainError as exc:
            detail = str(exc).lower()
            if "can't find" not in detail and "no server" not in detail and "session is invalid" not in detail:
                raise
    _save_captain_state(False)
    return captain_status(runner=runner)


def _status_text(status: dict) -> str:
    captain = "Running" if status.get("captain_running") else "Stopped"
    sandbox = "online" if status.get("container_running") else "offline"
    lanes = status.get("lanes") or []
    lines = [f"Captain · {captain}", f"Sandbox · {sandbox}", f"Lanes · {len(lanes)}"]
    for lane in lanes:
        lines.append(f"{lane.get('name')} · {lane.get('status') or 'idle'} · turn {lane.get('turn') or 0}")
    return "\n".join(lines)


def handle_builtin(text: str, *, runner=None) -> str | None:
    command = " ".join(str(text or "").strip().split())
    if command == "captain start":
        return _status_text(start_captain(runner=runner))
    if command == "captain stop":
        return _status_text(stop_captain(runner=runner))
    if command == "captain status":
        return _status_text(captain_status(runner=runner))
    if command == "captain lanes":
        rows = list_lanes(runner=runner) if container_running(runner=runner) else []
        if not rows:
            return "No lanes."
        return "\n".join(f"{row.get('name')} · {row.get('status') or 'idle'} · turn {row.get('turn') or 0}" for row in rows)
    if command.startswith("/swarm "):
        mission = str(text or "").strip()[len("/swarm "):].strip()
        if mission:
            started = start_swarm({"mode": "swarm", "prompt": mission, "agents": ["developer", "research"], "harness": "omp"}, runner=runner)
            lanes = ", ".join(row.get("lane") or "" for row in (started.get("lanes") or []))
            return f"Swarm {started.get('swarm_id')} launched ({lanes})"

    return None


def send_terminal(session: str, text: str, *, runner=None) -> dict:
    builtin = handle_builtin(text, runner=runner)
    if builtin is not None:
        if container_running(runner=runner):
            ensure_session(session, runner=runner)
        _append_term_log(session, f"$ {text.strip()}\n{builtin}")
        current = ""
        if container_running(runner=runner):
            try:
                current = read_session(session, runner=runner).get("output") or ""
            except CaptainError:
                current = builtin
        else:
            current = builtin
        return {"ok": True, "session": session, "builtin": True, "output": current}
    send_session(session, text, True, runner=runner)
    row = read_session(session, runner=runner)
    row["ok"] = True
    row["builtin"] = False
    return row


def global_terminal(lines: int = 120, *, runner=None) -> dict:
    ensure_session(_GLOBAL_SESSION, runner=runner)
    return read_session(_GLOBAL_SESSION, lines, runner=runner)


def agent_terminal(agent: str, lines: int = 120, *, runner=None) -> dict:
    session = agent_session_name(agent)
    ensure_session(session, runner=runner)
    row = read_session(session, lines, runner=runner)
    lanes = [lane for lane in list_lanes(runner=runner) if str(lane.get("agent") or "") == agent]
    row["agent"] = agent
    row["lanes"] = lanes
    return row


def captain_main_output(lines: int = 120, *, runner=None) -> dict:
    if not captain_running():
        return {"session": _CAPTAIN_SESSION, "output": "", "captain_running": False}
    ensure_session(_CAPTAIN_SESSION, runner=runner)
    row = read_session(_CAPTAIN_SESSION, lines, runner=runner)
    row["captain_running"] = True
    return row


def captain_status(*, runner=None) -> dict:
    running = container_running(runner=runner)
    return {
        "container_running": running,
        "captain_running": captain_running(),
        "container": container_name(),
        "lanes": list_lanes(runner=runner) if running else [],
        "spaces": [{"id": "cloud", "kind": "cloud", "name": "VPS Sandbox", "online": running}],
    }


def create_lane(name: str, project: str | None = None, prompt: str | None = None, agent: str | None = None, *, runner=None, swarm_id: str = "", mode: str = "", harness: str = "omp", max_turns: int = 20) -> dict:
    lane = check_lane(name)
    folder = check_lane(project or name, "project")
    if (agent or "").strip() == _SKIP_AGENT:
        raise CaptainError("agent is not available")
    _require_container(runner=runner)
    _exec(["mkdir", "-p", f"/workspace/{folder}"], runner=runner)
    sessions = _tmux_lanes(runner=runner)
    if lane not in sessions:
        _exec(["tmux", "new-session", "-d", "-s", f"lane-{lane}", "-c", f"/workspace/{folder}"], runner=runner)
    stamp = _now()
    summary = (prompt or "").strip()
    if summary and not summary.startswith("# Mission Brief"):
        try:
            from hermes_swarm.captain_memory import brief_for_prompt

            brief = brief_for_prompt(None, "mission") or brief_for_prompt(None, folder)
            if brief:
                summary = brief + "\n\nLane task:\n" + summary
        except Exception:
            pass
    meta = {
        "name": lane,
        "project": folder,
        "status": "running" if summary else "idle",
        "started_at": stamp,
        "updated_at": stamp,
        "prompt": summary[:240],
        "agent": (agent or "").strip()[:48],
        "swarm_id": swarm_id,
        "mode": mode,
        "max_turns": max(1, min(int(max_turns or 20), 80)),
        "turn": 0,
    }
    host = _project_dir(folder)
    host.mkdir(parents=True, exist_ok=True)
    (host / _META_FILE).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if summary:
        task = f"# Captain task\n\n{summary}\n"
        _exec(["tee", f"/workspace/{folder}/{_TASK_FILE}"], input_text=task, runner=runner)
        binary = "/usr/local/bin/captain-swarm" if harness == "omp" else "/usr/local/bin/herdz-harness"
        command = f"{binary} --project {folder} --task-file /workspace/{folder}/{_TASK_FILE}"
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "-l", "--", command], runner=runner)
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "Enter"], runner=runner)
    _write_meta(folder, meta, runner=runner)
    return _lane_row(lane, folder, meta)


def read_lane(name: str, lines: int = 120, *, runner=None) -> dict:
    lane = check_lane(name)
    count = max(1, min(int(lines or 120), 400))
    _require_container(runner=runner)
    output = strip_ansi(_exec(["tmux", "capture-pane", "-p", "-J", "-S", f"-{count}", "-t", f"lane-{lane}"], runner=runner))
    meta = {}
    project = lane
    root = workspaces_root()
    if root.is_dir():
        for path in root.iterdir():
            if path.is_dir() and LANE_RE.fullmatch(path.name):
                row = _read_meta(path.name)
                if str(row.get("name") or path.name) == lane:
                    meta = row
                    project = path.name
                    break
    row = _lane_row(lane, project, meta or None)
    row["output"] = output
    return row


def send_input(name: str, text: str, enter: bool = True, *, runner=None) -> dict:
    lane = check_lane(name)
    payload = text if isinstance(text, str) else ""
    if "\x00" in payload:
        raise CaptainError("input is invalid")
    _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "-l", "--", payload], runner=runner)
    if enter:
        _exec(["tmux", "send-keys", "-t", f"lane-{lane}", "Enter"], runner=runner)
    return {"ok": True, "name": lane}


def stop_lane(name: str, *, runner=None) -> dict:
    lane = check_lane(name)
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
            if path.is_dir() and LANE_RE.fullmatch(path.name):
                meta = _read_meta(path.name)
                if str(meta.get("name") or path.name) == lane:
                    project = path.name
                    meta["status"] = "stopped"
                    meta["updated_at"] = _now()
                    _write_meta(project, meta, runner=runner)
                    break
    return {"ok": True, "name": lane, "status": "stopped"}


def resolve_preview_file(workspaces_root: Path | str, project: str, rel_path: str = "") -> Path:
    folder = check_lane(project, "project")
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


def _groups_path() -> Path:
    return workspaces_root() / _GROUPS_FILE


def _load_groups() -> list[dict]:
    data = _read_json(_groups_path())
    rows = data.get("groups") if isinstance(data.get("groups"), list) else []
    return [row for row in rows if isinstance(row, dict)]


def _save_groups(rows: list[dict]) -> None:
    path = _groups_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"groups": rows}, indent=2) + "\n", encoding="utf-8")


def _clean_agents(agents: list) -> list[str]:
    found = []
    for item in agents or []:
        name = str(item or "").strip()
        if not name or name == _SKIP_AGENT:
            continue
        slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:40]
        found.append(check_name(slug or name, "agent"))
    if not found:
        raise CaptainError("choose at least one agent")
    return found


def start_swarm(payload: dict, *, runner=None) -> dict:
    mode = str(payload.get("mode") or "swarm").strip().lower()
    if mode not in {"swarm", "council"}:
        raise CaptainError("mode is invalid")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise CaptainError("prompt is required")
    agents = _clean_agents(payload.get("agents") if isinstance(payload.get("agents"), list) else [])
    raw_name = str(payload.get("name") or "").strip()
    group = check_name(raw_name) if raw_name else check_name("g" + datetime.now(timezone.utc).strftime("%H%M%S"))
    harness = str(payload.get("harness") or "omp").strip() or "omp"
    if harness not in {"herdz-harness", "omp"}:
        raise CaptainError("harness is invalid")
    try:
        max_turns = int(payload.get("max_turns") or 20)
    except (TypeError, ValueError) as exc:
        raise CaptainError("max_turns is invalid") from exc
    prompts = payload.get("per_agent_prompts") if isinstance(payload.get("per_agent_prompts"), dict) else {}
    _require_container(runner=runner)
    lanes = []
    for agent in agents:
        lane = check_lane(f"{group}-{agent}")
        role = str(prompts.get(agent) or "").strip()
        if mode == "council":
            task = role or f"Council. You are {agent}. Give an independent proposal and critique.\n\nMission:\n{prompt}"
        else:
            task = role or f"Swarm lane for {agent}. Execute your part of the mission.\n\nMission:\n{prompt}"
        create_lane(lane, lane, task, agent, runner=runner, swarm_id=group, mode=mode, harness=harness, max_turns=max_turns)
        lanes.append({"lane": lane, "agent": agent, "status_hint": "running"})
    schedule = str(payload.get("schedule") or "parallel").strip().lower()
    if schedule not in {"parallel", "serial"}:
        schedule = "parallel"
    record = {
        "swarm_id": group,
        "name": group,
        "mode": mode,
        "schedule": schedule,
        "prompt": prompt[:500],
        "created_at": _now(),
        "lanes": lanes,
        "models": [str(item) for item in (payload.get("models") or []) if str(item).strip()][:8],
    }
    rows = [row for row in _load_groups() if row.get("swarm_id") != group]
    rows.append(record)
    _save_groups(rows)
    return swarm_status(group, runner=runner)


def _elapsed(started: str) -> int:
    try:
        stamp = datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0
    return max(0, int(time.time() - stamp))


def swarm_status(swarm_id: str, *, runner=None) -> dict:
    group = check_name(swarm_id, "swarm")
    record = next((row for row in _load_groups() if row.get("swarm_id") == group), None)
    if record is None:
        raise CaptainError("swarm not found")
    members = []
    counts = {"running": 0, "done": 0, "failed": 0, "total": 0}
    for item in record.get("lanes") or []:
        lane = str(item.get("lane") or "")
        agent = str(item.get("agent") or "")
        if agent == _SKIP_AGENT or not LANE_RE.fullmatch(lane):
            continue
        detail = {"name": lane, "agent": agent, "status": "idle", "output": "", "preview_url": ""}
        if container_running(runner=runner):
            try:
                detail = read_lane(lane, 20, runner=runner)
            except CaptainError:
                detail["status"] = "failed"
        status = str(detail.get("status") or "idle")
        if status in counts:
            counts[status] += 1
        elif status == "stopped":
            counts["failed"] += 1
        counts["total"] += 1
        members.append(
            {
                "lane": lane,
                "agent": agent,
                "status": status,
                "turn": int(detail.get("turn") or 0),
                "max_turns": int(detail.get("max_turns") or 0),
                "elapsed_sec": _elapsed(str(detail.get("started_at") or record.get("created_at") or "")),
                "last_step": str(detail.get("last_step") or detail.get("prompt") or ""),
                "output": str(detail.get("output") or ""),
                "preview_url": str(detail.get("preview_url") or ""),
                "proof": "ready" if detail.get("preview_url") else "",
            }
        )
    done = counts["done"] + counts["failed"]
    total = counts["total"] or 1
    finished = counts["total"] > 0 and counts["running"] == 0 and done >= counts["total"]
    synthesis = ""
    if finished:
        synthesis = "\n".join(f"{row['agent']}: {row['last_step'] or row['status']}" for row in members)
    mode = record.get("mode") or "swarm"
    takes = []
    verdict = ""
    if mode == "council":
        takes = []
        for row in members:
            take = str(row.get("last_step") or "").strip()
            if not take:
                lines = str(row.get("output") or "").strip().splitlines()
                take = lines[-1] if lines else str(row.get("status") or "")
            takes.append({"agent": row["agent"], "status": row["status"], "take": take})
        verdict = synthesis or ("Council still running." if counts["running"] else "No verdict yet.")
    return {
        "swarm_id": group,
        "name": record.get("name") or group,
        "mode": mode,
        "prompt": record.get("prompt") or "",
        "created_at": record.get("created_at") or "",
        "lanes": members,
        "counts": counts,
        "percent": int(round((done / total) * 100)) if counts["total"] else 0,
        "synthesis": synthesis,
        "takes": takes,
        "verdict": verdict,
        "elapsed_sec": _elapsed(str(record.get("created_at") or "")),
    }


def dispatch_verdict(swarm_id: str, lane: str = "", *, runner=None) -> dict:
    status = swarm_status(swarm_id, runner=runner)
    if status.get("mode") != "council":
        raise CaptainError("council not found")
    verdict = str(status.get("verdict") or status.get("synthesis") or "").strip()
    if not verdict:
        raise CaptainError("verdict is empty")
    name = check_lane(lane or f"{status['swarm_id']}-plan")
    return create_lane(name, name, f"Dispatch the winning council plan.\n\n{verdict}", "captain", runner=runner)


def list_swarms(*, runner=None) -> dict:
    return {"swarms": [swarm_status(str(row.get("swarm_id") or ""), runner=runner) for row in _load_groups() if row.get("swarm_id")]}


def stop_swarm(swarm_id: str, *, runner=None) -> dict:
    group = check_name(swarm_id, "swarm")
    record = next((row for row in _load_groups() if row.get("swarm_id") == group), None)
    if record is None:
        raise CaptainError("swarm not found")
    for item in record.get("lanes") or []:
        lane = str(item.get("lane") or "")
        if LANE_RE.fullmatch(lane):
            try:
                stop_lane(lane, runner=runner)
            except CaptainError:
                pass
    return swarm_status(group, runner=runner)
