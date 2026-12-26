"""Captain failover supervisor, lane watchdog, context handoff, and reload.

This module stays additive: live tmux/Captain process control remains in
`hermes_swarm.captain`. Tests can exercise context parsing, model routing,
rate limits, results, and alerts without Docker.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.captain_cockpit import (
    PRIMARY_MODEL,
    append_event,
    captain_home,
    list_lanes,
    load_state,
    save_state,
    state_dir,
)
from hermes_swarm.costs import _day_of, _today, summarize, workspace_roots

PRO_MODEL = "deepseek/deepseek-v4-pro"
FAILOVER_MODEL = "openrouter/deepseek/deepseek-chat-v3-0324"
ALLOWED_MODELS = (PRIMARY_MODEL, PRO_MODEL, FAILOVER_MODEL)
_MODEL_OK = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,79}$")
MAX_RESTARTS_PER_HOUR = 4
HANDOFF_PCT = 0.80
WARM_CACHE_TOKENS = 80_000
HANDOFF_CHAR_LIMIT = 2400
HANDOFF_FILE = "handoff.md"
_TOKEN_KEYS = (
    "totalTokens",
    "total_tokens",
    "contextTokens",
    "context_tokens",
    "used_tokens",
    "usedTokens",
    "tokens",
)
_WINDOW_KEYS = (
    "contextWindow",
    "context_window",
    "limit_tokens",
    "limitTokens",
    "maxTokens",
    "max_tokens",
)
_STALL_STATUSES = {"stalled", "error", "failed", "crashed", "dead"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def allowed_models() -> list[str]:
    return list(ALLOWED_MODELS)


def _walk_numbers(payload: Any, found: dict[str, int]) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in _TOKEN_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
                found["tokens"] = max(found.get("tokens", 0), int(value))
            elif key in _WINDOW_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
                found["window"] = max(found.get("window", 0), int(value))
            else:
                _walk_numbers(value, found)
    elif isinstance(payload, list):
        for item in payload:
            _walk_numbers(item, found)


def _jsonl_files(root: Path) -> list[Path]:
    omp = root / ".omp"
    if not omp.is_dir():
        return []
    files: list[Path] = []
    try:
        for path in omp.rglob("*.jsonl"):
            if path.is_file() and "skills" not in path.parts:
                files.append(path)
    except OSError:
        return []
    files.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    return files


def _as_int(value: Any) -> int:
    try:
        if value is None or str(value).strip() == "":
            return 0
        return int(value)
    except (TypeError, ValueError):
        return 0


def _read_stats_db(root: Path) -> dict[str, Any]:
    path = root / ".omp" / "stats.db"
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT total_tokens, input_tokens, cache_read_tokens, cache_write_tokens, model, session_file "
                "FROM messages ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    total, inp, cache_read, cache_write, model, session_file = row
    tokens = max(_as_int(total), _as_int(inp) + _as_int(cache_read) + _as_int(cache_write))
    return {
        "tokens": tokens,
        "model": str(model or ""),
        "session_file": str(session_file or ""),
        "source": str(path),
    }


def read_omp_context(home: Path | None = None) -> dict[str, Any]:
    del home
    root = captain_home()
    tokens = 0
    window = 128000
    source = ""
    for path in _jsonl_files(root):
        found: dict[str, int] = {}
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            _walk_numbers(payload, found)
        if found.get("tokens"):
            tokens = int(found["tokens"])
            if found.get("window"):
                window = int(found["window"])
            source = str(path)
            break
    if tokens <= 0:
        stats = _read_stats_db(root)
        if stats.get("tokens"):
            tokens = int(stats["tokens"])
            source = str(stats.get("source") or "")
    window = window or 128000
    pct = round(tokens / window, 4) if window else 0.0
    return {
        "context_tokens": tokens,
        "context_window": window,
        "context_pct": pct,
        "used_tokens": tokens,
        "limit_tokens": window,
        "ratio": pct,
        "compact_suggested": pct >= HANDOFF_PCT,
        "source": source,
    }


def _handoff_paths(home: Path) -> list[Path]:
    paths = [captain_home() / HANDOFF_FILE, state_dir(home) / "captain-handoff.md"]
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def latest_handoff_path(home: Path) -> Path:
    existing = [path for path in _handoff_paths(home) if path.is_file()]
    if existing:
        existing.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        return existing[0]
    return captain_home() / HANDOFF_FILE


def write_handoff(home: Path, *, reason: str = "manual", context: dict[str, Any] | None = None) -> str:
    ctx = context or read_omp_context(home)
    state = load_state(home)
    lanes = list_lanes(home).get("lanes") or []
    lane_bits = ", ".join(
        f"{row.get('name') or row.get('id')}:{row.get('status') or 'idle'}" for row in lanes[:12]
    ) or "none"
    summary = (
        f"Captain handoff at {_now()}. Reason: {reason}. "
        f"Context {int(ctx.get('context_tokens') or 0)}/{int(ctx.get('context_window') or 128000)} "
        f"({round(float(ctx.get('context_pct') or 0) * 100, 1)}%). "
        f"Active model {state.get('active_model') or PRIMARY_MODEL}. "
        f"Lanes: {lane_bits}. "
        f"Resume from CAPTAIN.md, the reconciled mission brief, and this handoff.md. Start a fresh session without --continue."
    )
    try:
        from hermes_swarm.captain_memory import brief_for_prompt

        brief = brief_for_prompt(home, "mission")
        if brief:
            summary = summary + "\n\n" + brief
    except Exception:
        pass
    summary = summary[:HANDOFF_CHAR_LIMIT]
    for path in _handoff_paths(home):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(summary + "\n", encoding="utf-8")
        except OSError:
            continue
    state["last_handoff"] = summary
    state["last_handoff_at"] = _now()
    state["last_handoff_pct"] = float(ctx.get("context_pct") or 0)
    save_state(home, state)
    append_event(home, "handoff", reason, direction="outbound")
    return summary


def _restart_budget(state: dict[str, Any]) -> list[float]:
    now = time.time()
    stamps = [float(item) for item in (state.get("restart_log") or []) if isinstance(item, (int, float))]
    return [stamp for stamp in stamps if now - stamp < 3600]


def can_restart(home: Path) -> bool:
    state = load_state(home)
    return len(_restart_budget(state)) < MAX_RESTARTS_PER_HOUR


def record_restart(home: Path) -> bool:
    state = load_state(home)
    stamps = _restart_budget(state)
    if len(stamps) >= MAX_RESTARTS_PER_HOUR:
        state["restart_log"] = stamps
        save_state(home, state)
        return False
    stamps.append(time.time())
    state["restart_log"] = stamps
    save_state(home, state)
    return True


def _captain_command(*, continue_session: bool, model: str) -> str:
    parts = ["/usr/local/bin/captain"]
    if continue_session:
        parts.append("--continue")
    if model:
        parts.extend(["--model", model])
    return " ".join(parts)


def restart_session(
    home: Path,
    *,
    continue_session: bool = False,
    reason: str = "reload",
    runner=None,
) -> dict[str, Any]:
    if not record_restart(home):
        append_event(home, "restart-limited", reason, direction="outbound")
        return {"ok": False, "error": "restart rate limit reached", "limited": True}
    state = load_state(home)
    model = str(state.get("active_model") or PRIMARY_MODEL)
    command = _captain_command(continue_session=continue_session, model=model)
    restarted = False
    try:
        from hermes_swarm import captain

        if captain.container_running(runner=runner) and captain.captain_running():
            captain.send_keys("captain-main", key="C-c", runner=runner)
            captain.send_terminal("captain-main", command, runner=runner)
            captain.send_terminal(
                "captain-main",
                "Read CAPTAIN.md and the latest handoff.md, then continue from that handoff.",
                runner=runner,
            )
            restarted = True
    except Exception:
        restarted = False
    append_event(
        home,
        "session-restart",
        f"{reason} continue={continue_session}",
        direction="outbound",
        command=command,
    )
    return {"ok": True, "restarted": restarted, "command": command, "continue": continue_session}


def handoff(home: Path, *, reason: str = "manual", restart: bool = True) -> dict[str, Any]:
    ctx = read_omp_context(home)
    summary = write_handoff(home, reason=reason, context=ctx)
    restarted = None
    if restart:
        restarted = restart_session(home, continue_session=False, reason=f"handoff:{reason}")
    state = load_state(home)
    context = dict(state.get("context") or {})
    context.update(
        {
            "used_tokens": 0,
            "limit_tokens": int(ctx.get("context_window") or 128000),
            "ratio": 0.0,
            "compact_suggested": False,
            "context_tokens": 0,
            "context_window": int(ctx.get("context_window") or 128000),
            "context_pct": 0.0,
        }
    )
    state["context"] = context
    save_state(home, state)
    return {
        "ok": True,
        "handoff": summary,
        "path": str(latest_handoff_path(home)),
        "restart": restarted,
        "context": ctx,
    }


def maybe_auto_handoff(home: Path) -> dict[str, Any] | None:
    ctx = read_omp_context(home)
    if float(ctx.get("context_pct") or 0) < HANDOFF_PCT:
        return None
    state = load_state(home)
    last_pct = float(state.get("last_handoff_pct") or 0)
    if last_pct >= HANDOFF_PCT and state.get("last_handoff_at"):
        return None
    return handoff(home, reason="auto-handoff", restart=True)


def warm_cache_enabled() -> bool:
    raw = os.environ.get("HERDZ_CAPTAIN_WARM_CACHE", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def session_idle(home: Path) -> bool:
    lanes = list_lanes(home).get("lanes") or []
    busy = [lane for lane in lanes if str(lane.get("status") or "") in {"working", "running"}]
    return not busy


def maybe_warm_cache(home: Path) -> dict[str, Any] | None:
    if not warm_cache_enabled():
        return None
    ctx = read_omp_context(home)
    if int(ctx.get("context_tokens") or 0) <= WARM_CACHE_TOKENS:
        return None
    if not session_idle(home):
        return None
    from hermes_swarm.captain_cockpit import compact

    return compact(home, reason="warm-cache")


def set_model(home: Path, model: str) -> dict[str, Any]:
    wanted = (model or "").strip()
    if wanted not in ALLOWED_MODELS and not _MODEL_OK.match(wanted):
        raise ValueError("model is invalid")
    state = load_state(home)
    previous = str(state.get("active_model") or PRIMARY_MODEL)
    state["active_model"] = wanted
    routing = dict(state.get("routing") or {})
    routing["active"] = wanted
    routing["primary"] = PRIMARY_MODEL
    routing["failover"] = [PRO_MODEL, FAILOVER_MODEL]
    routing["order"] = [PRIMARY_MODEL, PRO_MODEL, FAILOVER_MODEL]
    state["routing"] = routing
    save_state(home, state)
    append_event(home, "model", f"{previous} -> {wanted}", direction="inbound")
    try:
        from hermes_swarm import captain

        if captain.captain_running() and captain.container_running():
            captain.send_terminal("captain-main", f"/model {wanted}")
    except Exception:
        pass
    return {"ok": True, "active_model": wanted, "models": allowed_models(), "routing": routing}


def _next_model(current: str) -> str:
    order = list(ALLOWED_MODELS)
    if current not in order:
        return FAILOVER_MODEL
    index = order.index(current)
    return order[min(index + 1, len(order) - 1)]


def classify_failure(detail: str) -> str:
    text = (detail or "").lower()
    if any(token in text for token in ("quota", "insufficient_quota", "billing", "exceeded your current quota")):
        return "quota"
    if any(token in text for token in ("stall", "timeout", "503", "unavailable", "overloaded")):
        return "stall"
    return "error"


def handle_failure(home: Path, detail: str, *, active_turn: bool = False) -> dict[str, Any]:
    kind = classify_failure(detail)
    state = load_state(home)
    if kind == "quota":
        state["lanes_paused"] = True
        state["status"] = "paused"
        state["pause_reason"] = "quota"
        save_state(home, state)
        append_event(home, "quota-pause", detail[:180], direction="outbound")
        return {"ok": True, "action": "pause", "failover": False, "reason": "quota"}
    if kind == "stall":
        current = str(state.get("active_model") or PRIMARY_MODEL)
        nxt = _next_model(current)
        set_model(home, nxt)
        routing = load_state(home).get("routing") or {}
        routing["last_failover_reason"] = detail[:180]
        routing["last_failover_at"] = _now()
        state = load_state(home)
        state["routing"] = routing
        save_state(home, state)
        restarted = restart_session(home, continue_session=True, reason="failover")
        append_event(home, "failover", f"{current} -> {nxt}", direction="outbound")
        return {"ok": True, "action": "failover", "model": nxt, "restart": restarted, "continue": True}
    append_event(home, "supervisor-error", detail[:180], direction="outbound")
    return {"ok": False, "action": "none", "active_turn": active_turn}


def recovery_probe(home: Path, *, healthy: bool, active_turn: bool = False) -> dict[str, Any]:
    state = load_state(home)
    routing = dict(state.get("routing") or {})
    probe = dict(routing.get("recovery_probe") or {})
    probe["last_probe_at"] = _now()
    probe["healthy"] = bool(healthy)
    probe["target"] = PRIMARY_MODEL
    routing["recovery_probe"] = probe
    state["routing"] = routing
    current = str(state.get("active_model") or PRIMARY_MODEL)
    switched = False
    if healthy and current != PRIMARY_MODEL and not active_turn:
        state["active_model"] = PRIMARY_MODEL
        routing["active"] = PRIMARY_MODEL
        state["routing"] = routing
        switched = True
        append_event(home, "recovery", f"{current} -> {PRIMARY_MODEL}", direction="outbound")
    save_state(home, state)
    return {"ok": True, "switched": switched, "active_model": load_state(home).get("active_model"), "probe": probe}


def _alert_text(owner: str, action: str) -> str:
    return f"[{owner}] {action}"


def _save_alerts(home: Path, alerts: list[dict[str, Any]]) -> None:
    path = state_dir(home) / "captain-alerts.json"
    path.write_text(json.dumps({"alerts": alerts}, indent=2) + "\n", encoding="utf-8")


def load_alerts(home: Path) -> list[dict[str, Any]]:
    path = state_dir(home) / "captain-alerts.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows = payload.get("alerts") if isinstance(payload, dict) else payload
    return [row for row in (rows or []) if isinstance(row, dict)]


def emit_alert(home: Path, *, owner: str, action: str, subject: str) -> dict[str, Any]:
    alerts = load_alerts(home)
    key = (subject or owner or "captain").strip() or "captain"
    alerts = [row for row in alerts if str(row.get("subject") or "") != key]
    row = {
        "subject": key,
        "owner": owner,
        "action": action,
        "text": _alert_text(owner, action),
        "ts": _now(),
    }
    alerts.append(row)
    _save_alerts(home, alerts)
    append_event(home, "needs-you", row["text"], direction="outbound", subject=key)
    return row


def alerts_view(home: Path) -> dict[str, Any]:
    rows = load_alerts(home)
    return {"alerts": rows, "count": len(rows)}


def _repair_lane(lane: dict[str, Any], *, runner=None) -> bool:
    name = str(lane.get("name") or lane.get("id") or "")
    if not name:
        return False
    try:
        from hermes_swarm import captain

        if not captain.container_running(runner=runner):
            return False
        prompt = str(lane.get("prompt") or lane.get("last_step") or f"Resume lane {name}")
        captain.create_lane(name, str(lane.get("project") or name), prompt, str(lane.get("agent") or "") or None, runner=runner)
        return True
    except Exception:
        return False


def watchdog(home: Path, *, runner=None, repair: Callable[..., bool] | None = None) -> dict[str, Any]:
    lanes = list_lanes(home).get("lanes") or []
    repaired: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    fixer = repair or _repair_lane
    for lane in lanes:
        status = str(lane.get("raw_status") or lane.get("status") or "").lower()
        stalled = bool(lane.get("stalled")) or status in _STALL_STATUSES or status == "needs you"
        if not stalled:
            continue
        name = str(lane.get("name") or lane.get("id") or "")
        if not can_restart(home):
            skipped.append(name)
            emit_alert(home, owner=name or "captain", action="review stalled lane after restart limit", subject=name or "captain")
            continue
        record_restart(home)
        ok = False
        try:
            ok = bool(fixer(lane, runner=runner))
        except Exception:
            ok = False
        if ok:
            repaired.append(name)
            append_event(home, "watchdog-restart", name, direction="outbound")
        else:
            failed.append(name)
            emit_alert(home, owner=name or "captain", action="repair stalled lane", subject=name or "captain")
    return {"ok": True, "repaired": repaired, "failed": failed, "skipped": skipped}


def _today_stamp(ts: str) -> bool:
    day = _day_of(ts)
    return day == _today() if day is not None else False


def results_today(home: Path, scope: str = "today") -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    wanted = "all" if str(scope or "").strip().lower() in {"all", "ready", "all-ready"} else "today"

    def add(ident: str, title: str, kind: str, ts: str = "", detail: str = "", extra: dict[str, Any] | None = None) -> None:
        if not ident or ident in seen:
            return
        seen.add(ident)
        row = {"id": ident, "title": title, "kind": kind, "ts": ts, "detail": detail}
        if extra:
            row.update(extra)
        items.append(row)

    for lane in list_lanes(home).get("lanes") or []:
        status = str(lane.get("status") or "").lower()
        if status not in {"done", "complete", "completed", "stopped"}:
            continue
        ts = str(lane.get("updated_at") or lane.get("started_at") or "")
        if wanted == "today" and ts and not _today_stamp(ts):
            continue
        name = str(lane.get("name") or lane.get("id") or "")
        add(f"lane:{name}", name, "lane", ts, str(lane.get("last_step") or status))
    for root in workspace_roots(home):
        if not root.is_dir():
            continue
        try:
            children = [path for path in root.iterdir() if path.is_dir()]
        except OSError:
            children = []
        for child in children:
            meta_path = child / ".captain-status.json"
            if not meta_path.is_file():
                meta_path = child / ".captain-meta.json"
            meta: dict[str, Any] = {}
            if meta_path.is_file():
                try:
                    loaded_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_meta, dict):
                        meta = loaded_meta
                except (OSError, json.JSONDecodeError):
                    meta = {}
            status = str(meta.get("status") or "").lower()
            state_path = child / ".captain" / "state.json"
            if not meta and not state_path.is_file() and not (child / "index.html").is_file():
                continue
            state_meta: dict[str, Any] = {}
            if state_path.is_file():
                try:
                    loaded = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state_meta = loaded
                except (OSError, json.JSONDecodeError):
                    state_meta = {}
            status = str(state_meta.get("status") or status).lower()
            if status not in {"done", "complete", "completed", "ready"}:
                if (child / "index.html").is_file() and status in {"", "idle"}:
                    status = "ready"
                else:
                    continue
            ts = str(state_meta.get("updated_at") or meta.get("updated_at") or meta.get("finished_at") or "")
            if wanted == "today" and ts and not _today_stamp(ts):
                continue
            preview = f"/api/captain/preview/{child.name}/" if (child / "index.html").is_file() or (child / "dist" / "index.html").is_file() else ""
            add(
                f"workspace:{child.name}",
                str(state_meta.get("title") or child.name),
                "workspace",
                ts,
                str(state_meta.get("summary") or status),
                {
                    "status": "ready" if status == "ready" else "done",
                    "cost_usd": float(state_meta.get("cost_usd") or meta.get("cost_usd") or 0),
                    "preview_url": preview,
                    "commit": str((meta.get("last_commit") or "")),
                    "verification": str(state_meta.get("verification") or meta.get("verification") or ""),
                },
            )
            status = "done"
            swarm_id = str(meta.get("swarm_id") or "")
            if swarm_id:
                add(f"swarm:{swarm_id}", swarm_id, "swarm", ts, status)
    items.sort(key=lambda row: str(row.get("ts") or ""), reverse=True)
    return {"results": items, "count": len(items), "day": _today().isoformat(), "scope": wanted}


def tmux_session_created(*, runner=None) -> int | None:
    try:
        from hermes_swarm import captain

        if not captain.container_running(runner=runner):
            return None
        text = captain._exec(
            ["tmux", "display-message", "-p", "-t", "captain-main", "#{session_created}"],
            runner=runner,
        )
    except Exception:
        return None
    raw = (text or "").strip().splitlines()
    if not raw:
        return None
    try:
        epoch = int(raw[0].strip())
    except ValueError:
        return None
    return epoch if epoch > 0 else None


def ensure_started_at(home: Path, *, runner=None) -> str:
    state = load_state(home)
    started = str(state.get("started_at") or "").strip()
    if started:
        return started
    try:
        from hermes_swarm.captain import captain_running

        running = captain_running()
    except Exception:
        running = False
    if not running:
        return ""
    epoch = tmux_session_created(runner=runner)
    if not epoch:
        return ""
    started = datetime.fromtimestamp(epoch, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    state["started_at"] = started
    save_state(home, state)
    return started


def uptime_label(home: Path) -> str:
    started = ensure_started_at(home)
    if not started:
        return "UP 0m"
    try:
        stamp = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        return "UP 0m"
    seconds = max(0, int((datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours:
        return f"UP {hours}h {minutes}m"
    return f"UP {minutes}m"


def telemetry(home: Path) -> dict[str, Any]:
    costs = summarize(home)
    today = costs.get("today") or {}
    tokens = int(today.get("input_tokens") or 0) + int(today.get("output_tokens") or 0)
    ctx = read_omp_context(home)
    started = ensure_started_at(home)
    state = load_state(home)
    return {
        "uptime": uptime_label(home),
        "started_at": started or state.get("started_at") or "",
        "tokens_today": tokens,
        "context_tokens": ctx["context_tokens"],
        "context_window": ctx["context_window"],
        "context_pct": ctx["context_pct"],
        "active_model": state.get("active_model") or PRIMARY_MODEL,
        "models": allowed_models(),
        "costs": costs.get("compact") or {},
    }


def mark_started(home: Path) -> None:
    state = load_state(home)
    if not state.get("started_at"):
        state["started_at"] = _now()
        save_state(home, state)


def reload_captain(home: Path) -> dict[str, Any]:
    ctx = read_omp_context(home)
    summary = write_handoff(home, reason="reload", context=ctx)
    restarted = restart_session(home, continue_session=False, reason="reload")
    append_event(home, "reload", "captain reload", direction="inbound")
    return {"ok": True, "handoff": summary, "restart": restarted, "phase": "restarted"}


def tick(home: Path) -> dict[str, Any]:
    auto = maybe_auto_handoff(home)
    warm = None if auto else maybe_warm_cache(home)
    watch = watchdog(home)
    ctx = read_omp_context(home)
    return {"handoff": auto, "warm_cache": warm, "watchdog": watch, "context": ctx}
