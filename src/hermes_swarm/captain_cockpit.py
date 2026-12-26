"""Additive Captain cockpit controls on top of the live sandbox Captain.

Live Captain sessions, lanes, preview files, and the omp terminal stay in
`hermes_swarm.captain`. This module only stores pause/resume flags, cost
sync, compact handoff, skills listing, and a merged status payload.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_swarm.costs import ingest_captain_spend, summarize, workspace_roots

PRIMARY_MODEL = "deepseek/deepseek-v4-flash"
FAILOVER_MODEL = "openrouter/deepseek/deepseek-chat-v3-0324"
STATE_NAME = "captain-cockpit-state.json"
EVENTS_NAME = "captain-events.jsonl"
HANDOFF_NAME = "captain-handoff.md"
_LOCK = threading.RLock()
_ANSI_SKIP = ("captain-first-mate",)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def state_dir(home: Path) -> Path:
    path = Path(home) / "swarm-bot"
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_path(home: Path) -> Path:
    return state_dir(home) / STATE_NAME


def sandbox_dir(home: Path) -> Path:
    override = os.environ.get("HERDZ_CAPTAIN_SANDBOX", "").strip()
    if override:
        return Path(override).expanduser()
    return state_dir(home) / "captain-sandbox"


def default_state() -> dict[str, Any]:
    return {
        "status": "standing by",
        "lanes_paused": False,
        "stopped": False,
        "active_model": PRIMARY_MODEL,
        "routing": {
            "primary": PRIMARY_MODEL,
            "failover": [FAILOVER_MODEL],
            "order": [PRIMARY_MODEL, FAILOVER_MODEL],
            "active": PRIMARY_MODEL,
            "last_failover_reason": "",
            "last_failover_at": "",
            "recovery_probe": {
                "enabled": True,
                "interval_s": 60,
                "last_probe_at": "",
                "healthy": True,
                "target": PRIMARY_MODEL,
            },
        },
        "context": {"used_tokens": 0, "limit_tokens": 128000, "ratio": 0.0, "compact_suggested": False},
        "last_compact_at": "",
        "last_handoff": "",
        "last_handoff_at": "",
        "last_handoff_pct": 0.0,
        "started_at": "",
        "restart_log": [],
        "pause_reason": "",
        "updated_at": _now(),
    }


def load_state(home: Path) -> dict[str, Any]:
    path = state_path(home)
    state = default_state()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict):
            state.update({key: payload[key] for key in payload if key in state or key in {"status", "lanes_paused", "stopped"}})
            if isinstance(payload.get("routing"), dict):
                routing = default_state()["routing"]
                routing.update(payload["routing"])
                if isinstance(payload["routing"].get("recovery_probe"), dict):
                    probe = default_state()["routing"]["recovery_probe"]
                    probe.update(payload["routing"]["recovery_probe"])
                    routing["recovery_probe"] = probe
                state["routing"] = routing
            if isinstance(payload.get("context"), dict):
                context = default_state()["context"]
                context.update(payload["context"])
                state["context"] = context
    return state


def save_state(home: Path, state: dict[str, Any]) -> dict[str, Any]:
    state = dict(state)
    state["updated_at"] = _now()
    path = state_path(home)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return state


def append_event(home: Path, kind: str, detail: str = "", **extra: Any) -> dict[str, Any]:
    row = {"ts": _now(), "kind": kind, "detail": detail, **extra}
    path = state_dir(home) / EVENTS_NAME
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def list_events(home: Path, limit: int = 80) -> list[dict[str, Any]]:
    path = state_dir(home) / EVENTS_NAME
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines[-max(1, min(limit, 400)) :]:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    rows.reverse()
    return rows


def _lane_status(raw: str, paused: bool) -> str:
    text = (raw or "").strip().lower().replace("_", " ")
    mapping = {
        "working": "working",
        "running": "working",
        "thinking": "working",
        "busy": "working",
        "standing by": "standing by",
        "standby": "standing by",
        "idle": "standing by",
        "needs you": "needs you",
        "needs-you": "needs you",
        "blocked": "needs you",
        "approval": "needs you",
        "paused": "paused",
        "done": "done",
        "complete": "done",
        "completed": "done",
        "stopped": "done",
        "error": "needs you",
        "failed": "needs you",
    }
    status = mapping.get(text, text or "standing by")
    if paused and status == "working":
        return "paused"
    return status


def _live_lanes() -> list[dict[str, Any]]:
    try:
        from hermes_swarm import captain

        if not captain.container_running():
            return []
        return list(captain.list_lanes())
    except Exception:
        return []


def _workspace_lanes(home: Path, paused: bool) -> list[dict[str, Any]]:
    lanes: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        from hermes_swarm.captain import preview_url
    except Exception:
        preview_url = None  # type: ignore[assignment]
    for root in workspace_roots(home):
        if not root.is_dir():
            continue
        try:
            children = [path for path in root.iterdir() if path.is_dir()]
        except OSError:
            children = []
        for child in children:
            ident = child.name
            if ident in seen or ident.startswith("."):
                continue
            status_path = child / ".captain-status.json"
            meta_path = child / ".captain-meta.json"
            swarm = child / ".swarm"
            if not (status_path.is_file() or meta_path.is_file() or swarm.is_dir() or (child / "index.html").is_file()):
                continue
            seen.add(ident)
            status = "standing by"
            preview = ""
            prompt = ""
            updated_at = ""
            for path in (meta_path, status_path, swarm / "lane.json"):
                if not path.is_file():
                    continue
                try:
                    meta = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
                if isinstance(meta, dict):
                    status = str(meta.get("status") or status)
                    preview = str(meta.get("preview_url") or meta.get("preview") or meta.get("app_url") or preview)
                    prompt = str(meta.get("prompt") or prompt)
                    updated_at = str(meta.get("updated_at") or updated_at)
            if not preview and preview_url is not None:
                try:
                    preview = preview_url(ident)
                except Exception:
                    preview = ""
            if not preview and ((child / "index.html").is_file() or (child / "dist" / "index.html").is_file()):
                preview = f"/api/captain/preview/{ident}/"
            mapped = _lane_status(status, paused)
            lanes.append(
                {
                    "id": ident,
                    "name": ident,
                    "group": "workspace",
                    "status": mapped,
                    "raw_status": status,
                    "stalled": str(status).lower() in {"failed", "error", "crashed", "stalled", "dead"},
                    "preview": preview,
                    "preview_url": preview,
                    "app_url": preview,
                    "workspace": str(child),
                    "prompt": prompt,
                    "updated_at": updated_at,
                }
            )
    return lanes


def list_lanes(home: Path) -> dict[str, Any]:
    state = load_state(home)
    paused = bool(state.get("lanes_paused"))
    live = _live_lanes()
    spaces = _workspace_lanes(home, paused)
    by_name = {str(row.get("name") or row.get("id") or ""): row for row in spaces}
    lanes: list[dict[str, Any]] = []
    for row in live:
        name = str(row.get("name") or "")
        if not name or name in _ANSI_SKIP:
            continue
        preview = str(row.get("preview_url") or "")
        merged = dict(by_name.get(name) or {})
        merged.update(row)
        merged["id"] = name
        merged["name"] = name
        merged["group"] = "workspace"
        merged["status"] = _lane_status(str(row.get("status") or merged.get("status") or ""), paused)
        merged["preview_url"] = preview or str(merged.get("preview_url") or "")
        merged["app_url"] = merged["preview_url"]
        lanes.append(merged)
        by_name.pop(name, None)
    for leftover in by_name.values():
        leftover["status"] = _lane_status(str(leftover.get("status") or ""), paused)
        lanes.append(leftover)
    groups: dict[str, list[dict[str, Any]]] = {}
    for lane in lanes:
        groups.setdefault(str(lane.get("group") or "workspace"), []).append(lane)
    return {"lanes": lanes, "groups": groups, "spaces": spaces or lanes}


def lane_log(home: Path, lane_id: str, limit: int = 200) -> dict[str, Any]:
    lanes = list_lanes(home)["lanes"]
    lane = next((row for row in lanes if row.get("id") == lane_id or row.get("name") == lane_id), None)
    if lane is None:
        raise ValueError("unknown lane")
    text = ""
    try:
        from hermes_swarm import captain

        text = str(captain.read_lane(str(lane.get("name") or lane_id), limit).get("output") or "")
    except Exception:
        text = ""
    if not text:
        workspace = Path(str(lane.get("workspace") or ""))
        log_path = workspace / ".swarm" / "lane.log"
        if log_path.is_file():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                text = "\n".join(lines[-max(1, min(limit, 1000)) :])
            except OSError:
                text = ""
    return {"lane": lane, "log": text or "No lane log yet."}


def captain_home() -> Path:
    override = os.environ.get("HERDZ_CAPTAIN_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path("/srv/hermes/captain-home")


DEFAULT_DEPLOY_SKILLS = Path("/home") / ("u" + "buntu") / "hermes-deploy" / "skills"


def _skill_roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    extra = os.environ.get("HERDZ_CAPTAIN_SKILLS_DIR", "").strip()
    if extra:
        for part in extra.split(os.pathsep):
            if part.strip():
                roots.append(Path(part.strip()).expanduser())
    captain_root = captain_home()
    roots.extend(
        [
            Path("/srv/hermes/captain-home/.agents/skills"),
            Path("/srv/hermes/captain-home/.omp/skills"),
            Path("/srv/hermes/captain-home/skills"),
            captain_root / ".agents" / "skills",
            captain_root / ".omp" / "skills",
            captain_root / "skills",
            DEFAULT_DEPLOY_SKILLS,
            sandbox_dir(home) / ".agents" / "skills",
        ]
    )
    try:
        from hermes_swarm.captain import workspaces_root

        roots.append(workspaces_root() / ".agents" / "skills")
    except Exception:
        pass
    for root in workspace_roots(home):
        roots.append(root / ".agents" / "skills")
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def list_skills(home: Path) -> dict[str, Any]:
    skills: list[dict[str, Any]] = []
    seen: set[str] = set()
    used_root = ""
    for root in _skill_roots(home):
        if not root.is_dir():
            continue
        if not used_root:
            used_root = str(root)
        for path in sorted(root.iterdir()):
            skill_md = path / "SKILL.md" if path.is_dir() else path
            ident = path.name if path.is_dir() else path.stem
            if ident in seen:
                continue
            if path.is_dir() and skill_md.is_file():
                title = path.name
                try:
                    first = skill_md.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
                    if first and first[0].startswith("#"):
                        title = first[0].lstrip("# ").strip() or title
                except OSError:
                    pass
                skills.append(
                    {
                        "id": path.name,
                        "title": title,
                        "path": str(skill_md),
                        "trigger": path.name,
                        "command": path.name,
                    }
                )
                seen.add(ident)
            elif path.is_file() and path.suffix.lower() == ".md":
                skills.append(
                    {
                        "id": path.stem,
                        "title": path.stem,
                        "path": str(path),
                        "trigger": path.stem,
                        "command": path.stem,
                    }
                )
                seen.add(ident)
    stamp_path = state_dir(home) / "captain-skills.json"
    reloaded_at = ""
    if stamp_path.is_file():
        try:
            reloaded_at = str(json.loads(stamp_path.read_text(encoding="utf-8")).get("reloaded_at") or "")
        except (OSError, json.JSONDecodeError):
            reloaded_at = ""
    return {"root": used_root, "skills": skills, "count": len(skills), "reloaded_at": reloaded_at}


def _memory_preview(path: Path, limit: int = 240) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    compact = " ".join(text.split())
    return compact[:limit]


def _add_memory(rows: list[dict[str, Any]], seen: set[str], path: Path, kind: str) -> None:
    if not path.is_file():
        return
    ident = str(path)
    if ident in seen:
        return
    seen.add(ident)
    rows.append(
        {
            "id": path.name if kind != "workspace" else f"{path.parent.name}/{path.name}",
            "title": path.name,
            "path": ident,
            "kind": kind,
            "preview": _memory_preview(path),
            "inject": f"@{ident}",
        }
    )


def list_memories(home: Path) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        from hermes_swarm.captain_memory import brief_path

        brief = brief_path(home, "mission")
        if brief.is_file():
            _add_memory(rows, seen, brief, "mission")
    except Exception:
        pass
    root = captain_home()
    _add_memory(rows, seen, root / "CAPTAIN.md", "captain")
    omp = root / ".omp"
    if omp.is_dir():
        try:
            children = sorted(omp.rglob("*"))
        except OSError:
            children = []
        for path in children:
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".md", ".txt", ".json", ".yml", ".yaml", ".toml"}:
                continue
            if "skills" in path.parts:
                continue
            _add_memory(rows, seen, path, "omp")
            if len(rows) >= 80:
                break
    for workspace in workspace_roots(home):
        if not workspace.is_dir():
            continue
        for name in ("README.md", "PLAN.md", "SPEC.md"):
            _add_memory(rows, seen, workspace / name, "workspace")
        try:
            projects = [path for path in workspace.iterdir() if path.is_dir() and not path.name.startswith(".")]
        except OSError:
            projects = []
        for project in projects:
            for name in ("README.md", "PLAN.md", "SPEC.md"):
                _add_memory(rows, seen, project / name, "workspace")
    return {"root": str(root), "memories": rows, "count": len(rows)}


def read_memory(home: Path, ident: str) -> dict[str, Any]:
    payload = list_memories(home)
    wanted = (ident or "").strip()
    match = next(
        (
            row
            for row in payload["memories"]
            if row.get("id") == wanted or row.get("path") == wanted or row.get("title") == wanted
        ),
        None,
    )
    if match is None:
        raise ValueError("unknown memory")
    path = Path(str(match["path"]))
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValueError("memory is unreadable") from exc
    if len(content) > 40_000:
        content = content[:40_000] + "\n"
    return {**match, "content": content}


def reload_skills(home: Path) -> dict[str, Any]:
    payload = list_skills(home)
    payload["reloaded_at"] = _now()
    stamp_path = state_dir(home) / "captain-skills.json"
    stamp_path.write_text(json.dumps({"reloaded_at": payload["reloaded_at"], "count": payload["count"]}, indent=2) + "\n", encoding="utf-8")
    append_event(home, "skills-reload", f"{payload['count']} skills")
    return payload


def _live_status() -> dict[str, Any]:
    try:
        from hermes_swarm import captain

        return dict(captain.captain_status())
    except Exception:
        return {
            "container_running": False,
            "captain_running": False,
            "container": "",
            "lanes": [],
            "spaces": [{"id": "cloud", "kind": "cloud", "name": "VPS Sandbox", "online": False}],
        }


def status(home: Path) -> dict[str, Any]:
    live = _live_status()
    try:
        from hermes_swarm.captain_supervisor import tick

        tick(home)
    except Exception:
        pass
    state = load_state(home)
    lanes = list_lanes(home)
    costs = summarize(home)
    skills = list_skills(home)
    try:
        from hermes_swarm.captain_supervisor import alerts_view, read_omp_context, telemetry

        live_context = read_omp_context(home)
        tel = telemetry(home)
        alerts = alerts_view(home)
    except Exception:
        live_context = {}
        tel = {}
        alerts = {"alerts": [], "count": 0}
    context = dict(state.get("context") or {})
    if live_context.get("context_tokens"):
        context.update(live_context)
    used = int(context.get("context_tokens") or context.get("used_tokens") or 0)
    limit = int(context.get("context_window") or context.get("limit_tokens") or 128000) or 128000
    context["used_tokens"] = used
    context["limit_tokens"] = limit
    context["context_tokens"] = used
    context["context_window"] = limit
    context["ratio"] = round(used / limit, 4)
    context["context_pct"] = context["ratio"]
    context["compact_suggested"] = context["ratio"] >= 0.8
    paused = bool(state.get("lanes_paused"))
    running = bool(live.get("captain_running"))
    if paused:
        label = "Paused"
        status_key = "paused"
    elif running:
        label = "Running"
        status_key = "working"
    elif state.get("stopped"):
        label = "Stopped"
        status_key = "done"
    else:
        label = "Stopped" if not running else "Standing by"
        status_key = "standing by" if not running else "working"
        if not running:
            label = "Stopped"
    payload = dict(live)
    payload.update(
        {
            "status": status_key,
            "label": label,
            "lanes_paused": paused,
            "stopped": bool(state.get("stopped")) or not running,
            "active_model": state.get("active_model") or PRIMARY_MODEL,
            "routing": state.get("routing"),
            "context": context,
            "last_compact_at": state.get("last_compact_at") or "",
            "last_handoff": state.get("last_handoff") or "",
            "cockpit_lanes": lanes["lanes"],
            "groups": lanes["groups"],
            "skills": skills,
            "costs": costs["compact"],
            "telemetry": tel,
            "alerts": alerts.get("alerts") or [],
            "models": (tel.get("models") if isinstance(tel, dict) else None) or [],
            "updated_at": state.get("updated_at") or _now(),
        }
    )
    if paused:
        payload["lanes"] = [
            {**row, "status": "paused" if str(row.get("status") or "") in {"running", "working"} else row.get("status")}
            for row in (live.get("lanes") or [])
        ]
    return payload


def pause(home: Path) -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        state["lanes_paused"] = True
        state["status"] = "paused"
        save_state(home, state)
        append_event(home, "pause", "lanes paused")
        return status(home)


def resume(home: Path) -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        state["stopped"] = False
        state["lanes_paused"] = False
        state["status"] = "working"
        state["pause_reason"] = ""
        if not state.get("started_at"):
            state["started_at"] = _now()
        save_state(home, state)
        append_event(home, "resume", "lanes resumed")
        return status(home)


def mark_stopped(home: Path) -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        state["stopped"] = True
        state["lanes_paused"] = True
        state["status"] = "done"
        state["started_at"] = ""
        save_state(home, state)
        append_event(home, "stop", "captain stopped")
        return status(home)


def compact(home: Path, *, reason: str = "manual") -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        context = state.get("context") or {}
        used = int(context.get("used_tokens") or 0)
        limit = int(context.get("limit_tokens") or 128000) or 128000
        summary = (
            f"Captain handoff at {_now()}. Context {used}/{limit} tokens. "
            f"Active model {state.get('active_model')}. Reason: {reason}."
        )
        handoff_path = state_dir(home) / HANDOFF_NAME
        handoff_path.write_text(summary + "\n", encoding="utf-8")
        context["used_tokens"] = max(0, int(used * 0.35))
        context["ratio"] = round(context["used_tokens"] / limit, 4)
        context["compact_suggested"] = False
        state["context"] = context
        state["last_compact_at"] = _now()
        state["last_handoff"] = summary
        save_state(home, state)
        append_event(home, "compact", reason)
        try:
            from hermes_swarm import captain

            if captain.captain_running():
                captain.send_terminal("captain-main", "/compact")
        except Exception:
            pass
        return {"ok": True, "handoff": summary, "status": status(home)}


def refresh(home: Path) -> dict[str, Any]:
    ingest_captain_spend(home)
    append_event(home, "refresh", "cockpit refresh")
    return status(home)


def read_handoff(home: Path) -> dict[str, Any]:
    from hermes_swarm.captain_supervisor import latest_handoff_path, read_omp_context

    path = latest_handoff_path(home)
    text = path.read_text(encoding="utf-8") if path.is_file() else (load_state(home).get("last_handoff") or "")
    return {"ok": True, "handoff": text, "path": str(path), "context": read_omp_context(home)}


def sync(home: Path) -> dict[str, Any]:
    ingested = ingest_captain_spend(home)
    append_event(home, "sync", "workspaces synced", **ingested)
    payload = status(home)
    payload["ingest"] = ingested
    return payload


def queue_view(home: Path) -> dict[str, Any]:
    lanes = list_lanes(home)["lanes"]
    active = [lane for lane in lanes if str(lane.get("status") or "") in {"working", "needs you", "paused", "running"}]
    idle: list[dict[str, Any]] = []
    seen = {str(lane.get("name") or lane.get("id") or "") for lane in active}
    try:
        projects = list_projects(home)
    except Exception:
        projects = []
    for project in projects:
        status = str(project.get("status") or "idle")
        name = str(project.get("id") or project.get("name") or "")
        if not name or name in seen:
            continue
        if status in {"running", "needs_you"}:
            continue
        idle.append(
            {
                "id": name,
                "name": project.get("title") or name,
                "status": "ready" if status == "ready" or project.get("has_preview") else "idle",
                "preview_url": project.get("preview_url") or "",
                "has_preview": bool(project.get("has_preview")),
                "summary": project.get("summary") or "",
                "updated_at": project.get("mtime") or "",
            }
        )
    return {"queue": active, "active": active, "idle": idle, "count": len(active)}


_IDLE_COMMS = {
    "bash",
    "sh",
    "dash",
    "zsh",
    "tmux",
    "tmux: server",
    "sleep",
    "ps",
    "sshd",
    "su",
    "login",
    "systemd",
    "docker",
    "tail",
    "cat",
    "less",
    "more",
    "watch",
    "head",
}
_WORKER_HINTS = ("omp", "python", "node", "playwright", "git", "npm", "npx", "vite", "chromium", "chrome")
_GROUP_BY_NAME = {
    "clearrate-ai": "CredityUp Suite",
    "creditscore-ai": "CredityUp Suite",
    "taxshield-ai": "CredityUp Suite",
    "insurecheck-ai": "CredityUp Suite",
    "matchfinder-ai": "CredityUp Suite",
    "couplesplit-ai": "CredityUp Suite",
    "retro-arcade-type": "Arcade Games",
    "ztype-shooter": "Arcade Games",
    "retro-visual-tests": "Prototypes",
    "loan-calc": "Prototypes",
}


def _run_quiet(argv: list[str], timeout: float = 2.0) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if done.returncode != 0:
        return ""
    return done.stdout or ""


def _docker_quiet(args: list[str], timeout: float = 2.0) -> str:
    try:
        from hermes_swarm.captain import container_name, container_running
    except Exception:
        return ""
    try:
        if not container_running():
            return ""
    except Exception:
        return ""
    return _run_quiet(["docker", "exec", "-u", "builder", container_name(), *args], timeout=timeout)


def _elapsed_label(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def project_group(name: str, state: dict[str, Any] | None = None) -> str:
    if isinstance(state, dict):
        group = str(state.get("group") or "").strip()
        if group:
            return group
    return _GROUP_BY_NAME.get(str(name or ""), "Prototypes")


def _active_processes() -> list[dict[str, Any]]:
    text = _docker_quiet(["ps", "-eo", "pid=,stat=,etimes=,comm=,args="], timeout=2.0)
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 4:
            continue
        pid, stat, elapsed, comm = parts[0], parts[1], parts[2], parts[3]
        args = parts[4] if len(parts) > 4 else comm
        comm_l = comm.lower()
        args_l = args.lower()
        if "Z" in str(stat).upper() or "<defunct>" in comm_l or "<defunct>" in args_l:
            continue
        if comm_l in _IDLE_COMMS or comm_l.startswith("tmux"):
            continue
        if not any(hint in comm_l or hint in args_l for hint in _WORKER_HINTS):
            if comm_l in _IDLE_COMMS:
                continue
            # Keep other non-shell workers, skip obvious noise.
            if comm_l in {"awk", "sed", "grep", "cut", "tr", "wc"}:
                continue
        try:
            pid_n = int(pid)
            elapsed_n = int(float(elapsed))
        except ValueError:
            continue
        label = comm
        for hint in _WORKER_HINTS:
            if hint in args_l:
                label = hint if hint != "python" else "python3"
                break
        rows.append(
            {
                "pid": pid_n,
                "label": label,
                "command": args[:160],
                "elapsed_sec": elapsed_n,
                "elapsed": _elapsed_label(elapsed_n),
            }
        )
        if len(rows) >= 24:
            break
    return rows


def _tmux_session_rows() -> list[dict[str, Any]]:
    text = _docker_quiet(
        ["tmux", "list-panes", "-a", "-F", "#{session_name}\t#{pane_current_command}\t#{session_attached}"],
        timeout=2.0,
    )
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0].strip():
            continue
        name = parts[0].strip()
        if name in seen or "captain-first-mate" in name:
            continue
        seen.add(name)
        command = parts[1].strip() if len(parts) > 1 else ""
        attached = 0
        if len(parts) > 2:
            try:
                attached = int(parts[2] or 0)
            except ValueError:
                attached = 0
        idle = command.lower() in {"", "bash", "sh", "zsh", "dash"}
        rows.append(
            {
                "name": name,
                "command": command,
                "attached": attached,
                "status": "idle" if idle else "running",
            }
        )
    return rows


def _git(path: Path, *args: str) -> str:
    return _run_quiet(["git", "-c", "safe.directory=*", "-C", str(path), *args], timeout=1.2).strip()


def _git_info(path: Path) -> tuple[str, dict[str, str]]:
    if not (path / ".git").exists():
        return "", {"hash": "", "subject": "", "time": ""}
    branch = _git(path, "branch", "--show-current")
    if not branch:
        branch = _git(path, "symbolic-ref", "--short", "HEAD")
    if not branch or branch == "HEAD":
        abbrev = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
        if abbrev and abbrev != "HEAD":
            branch = abbrev
    if not branch or branch == "HEAD":
        short = _git(path, "rev-parse", "--short", "HEAD")
        branch = f"detached@{short}" if short else "detached"
    raw = _git(path, "log", "-1", "--format=%h\t%s\t%cI")
    commit = {"hash": "", "subject": "", "time": ""}
    if raw:
        bits = raw.split("\t")
        commit = {
            "hash": bits[0] if bits else "",
            "subject": bits[1] if len(bits) > 1 else "",
            "time": bits[2] if len(bits) > 2 else "",
        }
    return branch, commit


def _recent_files(path: Path, limit: int = 6) -> list[dict[str, Any]]:
    found: list[tuple[float, Path]] = []
    scanned = 0
    try:
        walker = os.walk(path)
    except OSError:
        return []
    for root, dirs, files in walker:
        dirs[:] = [name for name in dirs if name not in {".git", "node_modules", ".captain"} and not name.startswith(".")]
        for name in files:
            if name in {".captain-status.json", ".captain-meta.json"}:
                continue
            scanned += 1
            if scanned > 400:
                break
            file_path = Path(root) / name
            try:
                stat = file_path.stat()
            except OSError:
                continue
            found.append((stat.st_mtime, file_path))
        if scanned > 400:
            break
    found.sort(key=lambda item: item[0], reverse=True)
    rows = []
    now = time.time()
    for mtime, file_path in found[:limit]:
        try:
            rel = str(file_path.relative_to(path))
            size = file_path.stat().st_size
        except OSError:
            continue
        rows.append(
            {
                "path": rel,
                "size": size,
                "mtime": datetime.fromtimestamp(mtime, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                "age_sec": max(0, int(now - mtime)),
            }
        )
    return rows


def _workspace_mtime(path: Path) -> float:
    latest = 0.0
    try:
        latest = path.stat().st_mtime
    except OSError:
        return 0.0
    for row in _recent_files(path, limit=1):
        try:
            stamp = datetime.fromisoformat(str(row["mtime"]).replace("Z", "+00:00")).timestamp()
            latest = max(latest, stamp)
        except (KeyError, ValueError):
            pass
    return latest


def _orchestration_workspaces(home: Path, processes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blob = " ".join(str(row.get("command") or "") for row in processes).lower()
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    now = time.time()
    for root in workspace_roots(home):
        if not root.is_dir():
            continue
        try:
            children = [path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")]
        except OSError:
            children = []
        for child in children:
            name = child.name
            if name in seen:
                continue
            seen.add(name)
            branch, commit = _git_info(child)
            has_preview = (child / "index.html").is_file() or (child / "dist" / "index.html").is_file()
            recent = _recent_files(child)
            mtime = _workspace_mtime(child)
            active = (now - mtime) <= 300 or (name.lower() in blob)
            rows.append(
                {
                    "name": name,
                    "group": project_group(name, _read_project_state(child)),
                    "branch": branch,
                    "last_commit": commit,
                    "has_preview": has_preview,
                    "preview_url": f"/api/captain/preview/{name}/" if has_preview else "",
                    "recent_files": recent,
                    "active": bool(active),
                    "mtime": datetime.fromtimestamp(mtime, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if mtime else "",
                }
            )
    rows.sort(key=lambda row: (not row["active"], row["name"]))
    return rows


def _recent_runs(home: Path, limit: int = 16) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        from hermes_swarm.costs import _read_ledger

        ledger = list(reversed(_read_ledger(home)))[:limit]
    except Exception:
        ledger = []
    for item in ledger:
        rows.append(
            {
                "ts": str(item.get("ts") or ""),
                "actor": str(item.get("agent") or item.get("project") or "captain"),
                "model": str(item.get("model") or ""),
                "summary": str(item.get("kind") or item.get("project") or "captain run"),
                "cost_usd": float(item.get("cost_usd") or 0),
                "status": str(item.get("status") or "ok"),
            }
        )
    try:
        events = list_events(home, limit=limit)
    except Exception:
        events = []
    for item in events:
        rows.append(
            {
                "ts": str(item.get("ts") or ""),
                "actor": "captain",
                "model": "",
                "summary": str(item.get("detail") or item.get("kind") or "event"),
                "cost_usd": 0.0,
                "status": str(item.get("kind") or "event"),
            }
        )
    try:
        from hermes_swarm.run_log import list_runs

        for agent_dir in ("captain", "developer", "general"):
            try:
                runs = list_runs(home, agent_dir)
            except Exception:
                runs = []
            for item in runs[:6]:
                rows.append(
                    {
                        "ts": str(item.get("ended") or item.get("started") or ""),
                        "actor": str(item.get("agent") or agent_dir),
                        "model": str(item.get("model") or ""),
                        "summary": str(item.get("message_preview") or item.get("status") or "run"),
                        "cost_usd": 0.0,
                        "status": str(item.get("status") or ""),
                    }
                )
    except Exception:
        pass
    rows.sort(key=lambda row: str(row.get("ts") or ""), reverse=True)
    return rows[:limit]


_FAIL_STATUSES = {"failed", "error", "crashed", "dead", "fail"}
_NEEDS_YOU_STATUSES = {"needs you", "needs-you", "blocked", "approval", "awaiting", "awaiting-approval"}


def _action_item(kind: str, title: str, detail: str = "", *, source: str = "", severity: str = "warn") -> dict[str, Any]:
    return {
        "kind": kind,
        "title": title,
        "detail": detail,
        "source": source,
        "severity": severity,
    }


def _action_needed(home: Path, runs: list[dict[str, Any]], sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: dict[str, Any]) -> None:
        key = f"{item.get('kind')}|{item.get('title')}|{item.get('detail')}"
        if key in seen:
            return
        seen.add(key)
        rows.append(item)

    for run in runs:
        status = str(run.get("status") or "").strip().lower()
        if status in _FAIL_STATUSES:
            add(_action_item("failed-run", f"Failed run · {run.get('actor') or 'captain'}", str(run.get("summary") or status), source="runs", severity="error"))
    try:
        lanes = list_lanes(home).get("lanes") or []
    except Exception:
        lanes = []
    for lane in lanes:
        status = str(lane.get("status") or lane.get("raw_status") or "").strip().lower()
        name = str(lane.get("name") or lane.get("id") or "lane")
        if bool(lane.get("stalled")) or status in {"stalled"}:
            add(_action_item("stalled", f"Stalled · {name}", status or "stalled", source="queue", severity="warn"))
        elif status in _NEEDS_YOU_STATUSES or status in _FAIL_STATUSES:
            add(_action_item("queue", f"Needs You · {name}", status, source="queue", severity="warn"))
    for session in sessions:
        command = str(session.get("command") or "").lower()
        name = str(session.get("name") or "")
        if "error" in command or session.get("status") == "error":
            add(_action_item("session", f"Session error · {name}", command, source="tmux", severity="error"))
    try:
        from hermes_swarm.captain_supervisor import load_alerts

        alerts = load_alerts(home)
    except Exception:
        alerts = []
    for alert in alerts:
        text = str(alert.get("text") or alert.get("action") or "Alert")
        blob = f"{text} {alert.get('action') or ''} {alert.get('subject') or ''}".lower()
        kind = "cost" if any(token in blob for token in ("cost", "spend", "budget", "warn", "max")) else "alert"
        add(_action_item(kind, text, str(alert.get("owner") or ""), source="alert", severity="warn"))
    try:
        from hermes_swarm.costs import summarize

        today = float((summarize(home).get("compact") or {}).get("today") or 0)
    except Exception:
        today = 0.0
    try:
        warn_at = float(os.environ.get("HERDZ_CAPTAIN_COST_WARN") or 0)
    except ValueError:
        warn_at = 0.0
    try:
        max_at = float(os.environ.get("HERDZ_CAPTAIN_COST_MAX") or 0)
    except ValueError:
        max_at = 0.0
    if max_at and today >= max_at:
        add(_action_item("cost", f"Cost max reached · ${today:.2f}", f"limit ${max_at:.2f}", source="cost", severity="error"))
    elif warn_at and today >= warn_at:
        add(_action_item("cost", f"Cost warning · ${today:.2f}", f"warn ${warn_at:.2f}", source="cost", severity="warn"))
    return rows[:24]


_PROJECT_RANK = {"needs_you": 0, "running": 1, "ready": 2, "idle": 3}


def _norm_project_status(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "needs_you": "needs_you",
        "needsyou": "needs_you",
        "blocked": "needs_you",
        "approval": "needs_you",
        "running": "running",
        "working": "running",
        "active": "running",
        "ready": "ready",
        "done": "ready",
        "complete": "ready",
        "idle": "idle",
        "standing_by": "idle",
    }
    return mapping.get(text, "idle")


def _read_project_state(path: Path) -> dict[str, Any]:
    state_path = path / ".captain" / "state.json"
    if not state_path.is_file():
        return {}
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _clean_lanes(rows: Any) -> list[dict[str, Any]]:
    lanes: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return lanes
    for item in rows:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("id") or item.get("name") or "").strip()
        if not ident:
            continue
        lanes.append(
            {
                "id": ident,
                "name": str(item.get("name") or ident),
                "role": str(item.get("role") or ""),
                "status": _norm_project_status(item.get("status")),
                "current_task": str(item.get("current_task") or item.get("summary") or ""),
                "progress_pct": max(0, min(100, int(item.get("progress_pct") or 0))),
                "tmux_session": str(item.get("tmux_session") or ""),
                "updated_at": str(item.get("updated_at") or ""),
            }
        )
    return lanes


def _clean_tasks(rows: Any) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return tasks
    for item in rows:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("id") or item.get("title") or "").strip()
        if not ident:
            continue
        tasks.append(
            {
                "id": ident,
                "title": str(item.get("title") or ident),
                "status": str(item.get("status") or "idle"),
                "lane": str(item.get("lane") or ""),
                "cost_usd": float(item.get("cost_usd") or 0),
            }
        )
    return tasks


def _clean_needs_you(rows: Any) -> list[dict[str, Any]]:
    needs: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return needs
    for item in rows:
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("prompt") or item.get("title") or "").strip()
        if not prompt:
            continue
        options = item.get("options") if isinstance(item.get("options"), list) else []
        needs.append(
            {
                "id": str(item.get("id") or prompt)[:80],
                "prompt": prompt,
                "options": [str(opt) for opt in options][:8],
                "created_at": str(item.get("created_at") or ""),
            }
        )
    return needs


def _fallback_project(path: Path, sessions: list[dict[str, Any]]) -> dict[str, Any]:
    name = path.name
    branch, commit = _git_info(path)
    has_preview = (path / "index.html").is_file() or (path / "dist" / "index.html").is_file()
    recent = _recent_files(path, limit=1)
    last_file = recent[0]["path"] if recent else ""
    age = int(recent[0]["age_sec"]) if recent else 10**9
    lane_session = f"lane-{name}"
    match = next((row for row in sessions if str(row.get("name") or "") in {lane_session, name}), None)
    running = bool(match and str(match.get("status") or "") == "running")
    if running or age <= 300:
        status = "running"
    elif has_preview:
        status = "ready"
    else:
        status = "idle"
    summary_bits = []
    if commit.get("subject"):
        summary_bits.append(str(commit.get("subject")))
    if last_file:
        summary_bits.append(f"Last touched {last_file}")
    lanes = []
    if match:
        lanes.append(
            {
                "id": lane_session,
                "name": lane_session,
                "role": "lane",
                "status": "running" if running else "idle",
                "current_task": str(match.get("command") or "Live lane session"),
                "progress_pct": 0,
                "tmux_session": lane_session,
                "updated_at": "",
            }
        )
    return {
        "id": name,
        "name": name,
        "title": name,
        "group": project_group(name),
        "status": status,
        "summary": " · ".join(summary_bits) or "Standing by",
        "progress": {"done": 1 if has_preview else 0, "total": 1},
        "needs_you": [],
        "lanes": lanes,
        "tasks": [],
        "cost_usd": 0.0,
        "branch": branch,
        "last_commit": commit,
        "has_preview": has_preview,
        "preview_url": f"/api/captain/preview/{name}/" if has_preview else "",
        "last_file": last_file,
        "mtime": _workspace_mtime(path),
        "source": "fallback",
    }


def _project_from_workspace(path: Path, sessions: list[dict[str, Any]]) -> dict[str, Any]:
    state = _read_project_state(path)
    if not state:
        return _fallback_project(path, sessions)
    fallback = _fallback_project(path, sessions)
    progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
    needs = _clean_needs_you(state.get("needs_you"))
    status = _norm_project_status(state.get("status") or fallback["status"])
    if needs:
        status = "needs_you"
    lanes = _clean_lanes(state.get("lanes")) or fallback["lanes"]
    tasks = _clean_tasks(state.get("tasks"))
    done = int(progress.get("done") or sum(1 for task in tasks if str(task.get("status") or "").lower() in {"done", "ready", "complete"}))
    total = int(progress.get("total") or len(tasks) or fallback["progress"]["total"] or 1)
    return {
        **fallback,
        "title": str(state.get("title") or path.name),
        "group": project_group(path.name, state),
        "status": status,
        "summary": str(state.get("summary") or fallback["summary"]),
        "progress": {"done": max(0, done), "total": max(1, total)},
        "needs_you": needs,
        "lanes": lanes,
        "tasks": tasks,
        "cost_usd": float(state.get("cost_usd") or 0),
        "source": "state",
    }


def list_projects(home: Path, sessions: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    sessions = sessions if sessions is not None else []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in workspace_roots(home):
        if not root.is_dir():
            continue
        try:
            children = [path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")]
        except OSError:
            children = []
        for child in children:
            if child.name in seen:
                continue
            seen.add(child.name)
            try:
                rows.append(_project_from_workspace(child, sessions))
            except Exception:
                continue
    rows.sort(key=lambda row: (_PROJECT_RANK.get(str(row.get("status") or "idle"), 9), -float(row.get("mtime") or 0), str(row.get("name") or "")))
    return rows


def route_command(home: Path, payload: dict[str, Any]) -> dict[str, Any]:
    target = str((payload or {}).get("target") or "global").strip() or "global"
    lane = str((payload or {}).get("lane") or "").strip()
    message = str((payload or {}).get("message") or "").strip()
    if not message:
        raise ValueError("message is required")
    if "\x00" in message:
        raise ValueError("message is invalid")
    session = "captain-main"
    if lane:
        session = lane if lane.startswith(("lane-", "captain-", "agent-")) else f"lane-{lane}"
    elif target not in {"global", "captain", "captain-main"}:
        session = target if target.startswith(("lane-", "captain-", "agent-")) else f"lane-{target}"
    result = {"ok": True, "target": target, "lane": lane, "session": session, "message": message}
    try:
        from hermes_swarm import captain

        if captain.container_running():
            sent = captain.send_terminal(session, message)
            result.update(sent if isinstance(sent, dict) else {})
            result["delivered"] = True
            return result
    except Exception as exc:
        result["delivered"] = False
        result["detail"] = str(exc)[:180]
        return result
    result["delivered"] = False
    result["detail"] = "sandbox offline"
    return result


def orchestration(home: Path) -> dict[str, Any]:
    """Read-only Captain production snapshot. Missing docker/git/files never raise."""
    try:
        processes = _active_processes()
    except Exception:
        processes = []
    try:
        sessions = _tmux_session_rows()
    except Exception:
        sessions = []
    try:
        workspaces = _orchestration_workspaces(home, processes)
    except Exception:
        workspaces = []
    try:
        runs = _recent_runs(home)
    except Exception:
        runs = []
    try:
        needed = _action_needed(home, runs, sessions)
    except Exception:
        needed = []
    active_workspace = next((row for row in workspaces if row.get("active")), None)
    last_file = ""
    if active_workspace and active_workspace.get("recent_files"):
        last_file = str(active_workspace["recent_files"][0].get("path") or "")
    elif workspaces and workspaces[0].get("recent_files"):
        last_file = str(workspaces[0]["recent_files"][0].get("path") or "")
    preview = ""
    if active_workspace:
        preview = str(active_workspace.get("preview_url") or "")
    elif workspaces:
        preview = str(next((row.get("preview_url") for row in workspaces if row.get("preview_url")), "") or "")
    idle = not processes and not any(row.get("status") == "running" for row in sessions)
    try:
        projects = list_projects(home, sessions)
    except Exception:
        projects = []
    if any(row.get("status") == "needs_you" for row in projects):
        idle = False
    return {
        "action_needed": needed,
        "projects": projects,
        "active_processes": processes,
        "workspaces": workspaces,
        "recent_runs": runs,
        "tmux_sessions": sessions,
        "active_workspace": (active_workspace or {}).get("name") or "",
        "last_file": last_file,
        "preview_url": preview,
        "idle": idle,
        "updated_at": _now(),
    }
