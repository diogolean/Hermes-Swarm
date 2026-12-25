"""Additive Captain cockpit controls on top of the live sandbox Captain.

Live Captain sessions, lanes, preview files, and the omp terminal stay in
`hermes_swarm.captain`. This module only stores pause/resume flags, cost
sync, compact handoff, skills listing, and a merged status payload.
"""

from __future__ import annotations

import json
import os
import threading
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
    lanes = [lane for lane in list_lanes(home)["lanes"] if lane.get("status") in {"working", "standing by", "needs you", "paused", "running"}]
    return {"queue": lanes, "count": len(lanes)}
