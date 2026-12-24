"""Captain cockpit state: lanes, pause/resume, routing failover, skills, terminal."""

from __future__ import annotations

import json
import os
import pty
import re
import select
import shutil
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_swarm.costs import ingest_captain_spend, summarize, workspace_roots

PRIMARY_MODEL = "deepseek/deepseek-v4-flash"
FAILOVER_MODEL = "openrouter/deepseek/deepseek-chat-v3-0324"
STATE_NAME = "captain-state.json"
EVENTS_NAME = "captain-events.jsonl"
TERMINAL_LOG = "captain-terminal.log"
LANE_STATUSES = ("working", "standing by", "needs you", "paused", "done")
_LOCK = threading.RLock()
_TERMINAL: dict[str, Any] = {"pid": 0, "fd": -1, "buffer": "", "source": "idle"}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b].*?(?:\x07|\x1b\\)|\x1b.")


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
        "last_heartbeat_at": 0,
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
        "error": "needs you",
        "failed": "needs you",
    }
    status = mapping.get(text, "standing by")
    if paused and status == "working":
        return "paused"
    return status


def _workspace_lanes(home: Path, paused: bool) -> list[dict[str, Any]]:
    lanes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in workspace_roots(home):
        if not root.is_dir():
            continue
        children = [root] if (root / ".swarm").is_dir() else []
        try:
            children.extend(path for path in root.iterdir() if path.is_dir())
        except OSError:
            pass
        for child in children:
            swarm = child / ".swarm"
            if not swarm.is_dir():
                continue
            ident = child.name
            if ident in seen:
                continue
            seen.add(ident)
            status = "standing by"
            log_path = swarm / "lane.log"
            meta_path = swarm / "lane.json"
            preview = ""
            app_url = ""
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
                if isinstance(meta, dict):
                    status = str(meta.get("status") or status)
                    preview = str(meta.get("preview") or meta.get("app_url") or "")
                    app_url = str(meta.get("app_url") or preview)
            lanes.append(
                {
                    "id": ident,
                    "name": ident,
                    "group": "workspace",
                    "status": _lane_status(status, paused),
                    "preview": preview,
                    "app_url": app_url,
                    "log_path": str(log_path) if log_path.is_file() else "",
                    "workspace": str(child),
                }
            )
    return lanes


def _swarm_lanes(home: Path, paused: bool) -> list[dict[str, Any]]:
    try:
        from hermes_swarm.swarm import list_swarms
    except Exception:
        return []
    lanes: list[dict[str, Any]] = []
    try:
        rows = list_swarms(home)
    except Exception:
        return []
    for plan in rows[:24]:
        ident = str(plan.get("id") or "")
        if not ident:
            continue
        lanes.append(
            {
                "id": ident,
                "name": str(plan.get("goal") or ident)[:80],
                "group": "swarm",
                "status": _lane_status(str(plan.get("status") or ""), paused),
                "preview": "",
                "app_url": "",
                "log_path": "",
                "workspace": "",
                "agent": str(plan.get("agent") or ""),
            }
        )
    return lanes


def list_lanes(home: Path) -> dict[str, Any]:
    state = load_state(home)
    paused = bool(state.get("lanes_paused"))
    spaces = _workspace_lanes(home, paused)
    swarm = _swarm_lanes(home, paused)
    lanes = spaces + swarm
    if not lanes:
        lanes = [
            {
                "id": "captain",
                "name": "Captain",
                "group": "captain",
                "status": "paused" if paused else ("done" if state.get("stopped") else str(state.get("status") or "standing by")),
                "preview": "",
                "app_url": "",
                "log_path": "",
                "workspace": str(sandbox_dir(home)),
            }
        ]
    groups: dict[str, list[dict[str, Any]]] = {}
    for lane in lanes:
        groups.setdefault(str(lane.get("group") or "workspace"), []).append(lane)
    return {"lanes": lanes, "groups": groups, "spaces": spaces}


def lane_log(home: Path, lane_id: str, limit: int = 200) -> dict[str, Any]:
    lanes = list_lanes(home)["lanes"]
    lane = next((row for row in lanes if row.get("id") == lane_id), None)
    if lane is None:
        raise ValueError("unknown lane")
    text = ""
    path = Path(str(lane.get("log_path") or ""))
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            text = "\n".join(lines[-max(1, min(limit, 1000)) :])
        except OSError:
            text = ""
    elif lane.get("group") == "swarm":
        try:
            from hermes_swarm.swarm import load_swarm, public_swarm

            plan = load_swarm(home, lane_id)
            if plan:
                public = public_swarm(plan)
                chunks = [str(public.get("goal") or "")]
                for worker in public.get("workers") or []:
                    chunks.append(f"{worker.get('title') or worker.get('id')}: {worker.get('status')}")
                    if worker.get("log"):
                        chunks.append(str(worker.get("log")))
                text = "\n".join(chunks)
        except Exception:
            text = ""
    if not text:
        text = terminal_snapshot(home).get("text") or "No lane log yet."
    return {"lane": lane, "log": text}


def list_skills(home: Path) -> dict[str, Any]:
    root = sandbox_dir(home) / ".agents" / "skills"
    skills: list[dict[str, Any]] = []
    if root.is_dir():
        for path in sorted(root.iterdir()):
            skill_md = path / "SKILL.md" if path.is_dir() else path
            if path.is_dir() and skill_md.is_file():
                title = path.name
                try:
                    first = skill_md.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
                    if first and first[0].startswith("#"):
                        title = first[0].lstrip("# ").strip() or title
                except OSError:
                    pass
                skills.append({"id": path.name, "title": title, "path": str(skill_md)})
            elif path.is_file() and path.suffix.lower() == ".md":
                skills.append({"id": path.stem, "title": path.stem, "path": str(path)})
    stamp_path = state_dir(home) / "captain-skills.json"
    reloaded_at = ""
    if stamp_path.is_file():
        try:
            reloaded_at = str(json.loads(stamp_path.read_text(encoding="utf-8")).get("reloaded_at") or "")
        except (OSError, json.JSONDecodeError):
            reloaded_at = ""
    return {"root": str(root), "skills": skills, "count": len(skills), "reloaded_at": reloaded_at}


def reload_skills(home: Path) -> dict[str, Any]:
    payload = list_skills(home)
    payload["reloaded_at"] = _now()
    stamp_path = state_dir(home) / "captain-skills.json"
    stamp_path.write_text(json.dumps({"reloaded_at": payload["reloaded_at"], "count": payload["count"]}, indent=2) + "\n", encoding="utf-8")
    append_event(home, "skills-reload", f"{payload['count']} skills")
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
        if state.get("stopped"):
            state["stopped"] = False
        state["lanes_paused"] = False
        state["status"] = "working"
        save_state(home, state)
        append_event(home, "resume", "lanes resumed")
        _ensure_terminal(home)
        return status(home)


def stop(home: Path, *, confirm: bool) -> dict[str, Any]:
    if not confirm:
        raise ValueError("stop requires explicit confirmation")
    with _LOCK:
        state = load_state(home)
        state["stopped"] = True
        state["lanes_paused"] = True
        state["status"] = "done"
        save_state(home, state)
        append_event(home, "stop", "captain stopped")
        _stop_terminal()
        return status(home)


def note_stall(home: Path, reason: str = "stall") -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        routing = state["routing"]
        order = list(routing.get("order") or [PRIMARY_MODEL, FAILOVER_MODEL])
        active = str(routing.get("active") or PRIMARY_MODEL)
        try:
            index = order.index(active)
        except ValueError:
            index = 0
        nxt = order[min(index + 1, len(order) - 1)]
        routing["active"] = nxt
        routing["last_failover_reason"] = reason
        routing["last_failover_at"] = _now()
        probe = routing.get("recovery_probe") or {}
        probe["healthy"] = nxt == PRIMARY_MODEL
        probe["last_probe_at"] = _now()
        probe["target"] = PRIMARY_MODEL
        routing["recovery_probe"] = probe
        state["routing"] = routing
        state["active_model"] = nxt
        save_state(home, state)
        append_event(home, "failover", reason, model=nxt)
        return status(home)


def probe_recovery(home: Path) -> dict[str, Any]:
    with _LOCK:
        state = load_state(home)
        routing = state["routing"]
        probe = routing.get("recovery_probe") or {}
        probe["last_probe_at"] = _now()
        probe["enabled"] = True
        # Recovery probe restores the primary route after a failover window.
        if routing.get("active") != PRIMARY_MODEL:
            routing["active"] = PRIMARY_MODEL
            state["active_model"] = PRIMARY_MODEL
            probe["healthy"] = True
            routing["last_failover_reason"] = ""
            append_event(home, "recovery", "primary model restored", model=PRIMARY_MODEL)
        else:
            probe["healthy"] = True
        routing["recovery_probe"] = probe
        state["routing"] = routing
        save_state(home, state)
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
        handoff_path = state_dir(home) / "captain-handoff.md"
        handoff_path.write_text(summary + "\n", encoding="utf-8")
        context["used_tokens"] = max(0, int(used * 0.35))
        context["ratio"] = round(context["used_tokens"] / limit, 4)
        context["compact_suggested"] = False
        state["context"] = context
        state["last_compact_at"] = _now()
        state["last_handoff"] = summary
        save_state(home, state)
        append_event(home, "compact", reason)
        _write_terminal(home, "\n/compact\n" + summary + "\n")
        try:
            send_terminal(home, "/compact\n")
        except Exception:
            pass
        return {"ok": True, "handoff": summary, "status": status(home)}


def refresh(home: Path) -> dict[str, Any]:
    ingest_captain_spend(home)
    append_event(home, "refresh", "cockpit refresh")
    return status(home)


def sync(home: Path) -> dict[str, Any]:
    ingested = ingest_captain_spend(home)
    append_event(home, "sync", "workspaces synced", **ingested)
    payload = status(home)
    payload["ingest"] = ingested
    return payload


def _terminal_log_path(home: Path) -> Path:
    return state_dir(home) / TERMINAL_LOG


def _plain_terminal(text: str) -> str:
    cleaned = _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    cleaned = cleaned.replace("\x00", "")
    lines = [line.rstrip() for line in cleaned.splitlines()]
    compact: list[str] = []
    blank = 0
    for line in lines:
        if line.strip():
            blank = 0
            compact.append(line)
        else:
            blank += 1
            if blank <= 1:
                compact.append("")
    return "\n".join(compact).strip()


def _write_terminal(home: Path, text: str) -> None:
    path = _terminal_log_path(home)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
    try:
        if path.stat().st_size > 400_000:
            tail = path.read_text(encoding="utf-8", errors="replace")[-200_000:]
            path.write_text(tail, encoding="utf-8")
    except OSError:
        pass
    with _LOCK:
        _TERMINAL["buffer"] = (_TERMINAL.get("buffer") or "") + text
        if len(_TERMINAL["buffer"]) > 200_000:
            _TERMINAL["buffer"] = _TERMINAL["buffer"][-120_000:]


def _omp_bin() -> str:
    if os.environ.get("HERDZ_CAPTAIN_OMP", "1").strip() in {"0", "off", "false", "no"}:
        return ""
    return shutil.which("omp") or ""


def _ensure_terminal(home: Path) -> None:
    with _LOCK:
        pid = int(_TERMINAL.get("pid") or 0)
        if pid:
            try:
                os.kill(pid, 0)
                return
            except OSError:
                _TERMINAL["pid"] = 0
                _TERMINAL["fd"] = -1
        state = load_state(home)
        if state.get("stopped"):
            return
        binary = _omp_bin()
        sandbox = sandbox_dir(home)
        sandbox.mkdir(parents=True, exist_ok=True)
        (sandbox / ".agents" / "skills").mkdir(parents=True, exist_ok=True)
        if not binary:
            banner = (
                "Captain harness standing by.\n"
                "omp is not on PATH in this environment.\n"
                "Live terminal will attach automatically when omp is available.\n"
            )
            if not _terminal_log_path(home).is_file():
                _write_terminal(home, banner)
            _TERMINAL["source"] = "harness"
            _heartbeat(home)
            if not state.get("lanes_paused"):
                state["status"] = "working"
                save_state(home, state)
            return
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(str(sandbox))
            os.execvpe(binary, [binary], env)
        _TERMINAL["pid"] = pid
        _TERMINAL["fd"] = fd
        _TERMINAL["source"] = "omp"
        thread = threading.Thread(target=_pump_terminal, args=(home, fd, pid), daemon=True)
        thread.start()
        threading.Timer(1.2, lambda: _skip_omp_intro(fd)).start()
        state = load_state(home)
        state["status"] = "working"
        save_state(home, state)
        append_event(home, "terminal", "omp attached")


def _skip_omp_intro(fd: int) -> None:
    try:
        os.write(fd, b"\n")
    except OSError:
        return


def _pump_terminal(home: Path, fd: int, pid: int) -> None:
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0.4)
        except (OSError, ValueError):
            break
        if fd in ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            _write_terminal(home, chunk.decode("utf-8", errors="replace"))
        try:
            waited = os.waitpid(pid, os.WNOHANG)
        except OSError:
            break
        if waited[0] == pid:
            break
    with _LOCK:
        if int(_TERMINAL.get("pid") or 0) == pid:
            _TERMINAL["pid"] = 0
            _TERMINAL["fd"] = -1
            _TERMINAL["source"] = "idle"


def _stop_terminal() -> None:
    with _LOCK:
        pid = int(_TERMINAL.get("pid") or 0)
        fd = int(_TERMINAL.get("fd") or -1)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        _TERMINAL["pid"] = 0
        _TERMINAL["fd"] = -1
        _TERMINAL["source"] = "idle"


def send_terminal(home: Path, text: str) -> dict[str, Any]:
    _ensure_terminal(home)
    payload = text if text.endswith("\n") else text + "\n"
    with _LOCK:
        fd = int(_TERMINAL.get("fd") or -1)
        source = str(_TERMINAL.get("source") or "idle")
    if fd >= 0:
        os.write(fd, payload.encode("utf-8"))
    else:
        _write_terminal(home, f"$ {payload}")
    append_event(home, "terminal-input", payload.strip()[:200])
    return terminal_snapshot(home)


def _heartbeat(home: Path) -> None:
    state = load_state(home)
    now = time.time()
    last = float(state.get("last_heartbeat_at") or 0)
    if now - last < 8:
        return
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    line = (
        f"[{stamp}Z] Captain {state.get('status') or 'standing by'} · "
        f"model {state.get('active_model') or PRIMARY_MODEL} · "
        f"lanes {'paused' if state.get('lanes_paused') else 'live'}\n"
    )
    state["last_heartbeat_at"] = now
    save_state(home, state)
    _write_terminal(home, line)


def terminal_snapshot(home: Path) -> dict[str, Any]:
    path = _terminal_log_path(home)
    text = ""
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    with _LOCK:
        live = str(_TERMINAL.get("buffer") or "")
        source = str(_TERMINAL.get("source") or "idle")
        pid = int(_TERMINAL.get("pid") or 0)
    if live and live not in text:
        text = text + live
    plain = _plain_terminal(text)
    lines = plain.splitlines()
    if len(lines) > 160:
        plain = "\n".join(lines[-160:])
    elif len(plain) > 80_000:
        plain = plain[-80_000:]
    return {
        "text": plain or "Captain terminal standing by.",
        "source": source if source != "idle" else ("omp" if pid else "harness"),
        "alive": bool(pid) or source == "harness",
        "omp": bool(_omp_bin()),
        "pid": pid,
    }


def status(home: Path) -> dict[str, Any]:
    _ensure_terminal(home)
    if not load_state(home).get("stopped"):
        _heartbeat(home)
    state = load_state(home)
    lanes = list_lanes(home)
    costs = summarize(home)
    skills = list_skills(home)
    context = state.get("context") or {}
    used = int(context.get("used_tokens") or 0)
    limit = int(context.get("limit_tokens") or 128000) or 128000
    context["ratio"] = round(used / limit, 4)
    context["compact_suggested"] = context["ratio"] >= 0.8
    state["context"] = context
    label = "paused" if state.get("lanes_paused") else ("done" if state.get("stopped") else str(state.get("status") or "standing by"))
    if label == "working":
        running = "Running"
    elif label == "paused":
        running = "Paused"
    elif label == "done":
        running = "Stopped"
    else:
        running = "Standing by"
    return {
        "status": label,
        "label": running,
        "lanes_paused": bool(state.get("lanes_paused")),
        "stopped": bool(state.get("stopped")),
        "active_model": state.get("active_model") or PRIMARY_MODEL,
        "routing": state.get("routing"),
        "context": context,
        "last_compact_at": state.get("last_compact_at") or "",
        "last_handoff": state.get("last_handoff") or "",
        "lanes": lanes["lanes"],
        "groups": lanes["groups"],
        "spaces": lanes["spaces"],
        "skills": skills,
        "costs": costs["compact"],
        "terminal": {
            "source": terminal_snapshot(home)["source"],
            "alive": terminal_snapshot(home)["alive"],
            "omp": bool(_omp_bin()),
        },
        "updated_at": state.get("updated_at") or _now(),
    }


def queue_view(home: Path) -> dict[str, Any]:
    lanes = [lane for lane in list_lanes(home)["lanes"] if lane.get("status") in {"working", "standing by", "needs you", "paused"}]
    return {"queue": lanes, "count": len(lanes)}
