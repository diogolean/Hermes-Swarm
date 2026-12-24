"""Compact per-agent run timelines for the panel (upload, vision, model, errors)."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_RUN_ID = re.compile(r"^[a-f0-9]{16,32}$")
_MAX_RUNS = 24
_MAX_STEP_DETAIL = 800


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def redact(text: str, secrets: list[str] | None = None) -> str:
    cleaned = str(text or "")
    for secret in secrets or []:
        if secret and len(secret) > 6:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = re.sub(r"(?i)(api[_-]?key|bearer|token|password)\s*[:=]\s*\S+", r"\1=[redacted]", cleaned)
    cleaned = re.sub(r"sk-[A-Za-z0-9]{16,}", "sk-[redacted]", cleaned)
    return cleaned[: _MAX_STEP_DETAIL]


def _agent_dir(home: Path, agent_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", (agent_id or "general").strip()) or "general"
    return home / "swarm-bot" / "run-logs" / safe


def _run_path(home: Path, agent_id: str, run_id: str) -> Path:
    return _agent_dir(home, agent_id) / f"{run_id}.json"


def _index_path(home: Path, agent_id: str) -> Path:
    return _agent_dir(home, agent_id) / "index.json"


def begin_run(home: Path, agent_id: str, run_id: str, *, model: str = "", message: str = "", secrets: list[str] | None = None) -> None:
    if not _RUN_ID.fullmatch(run_id or ""):
        return
    path = _run_path(home, agent_id, run_id)
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, dict) and isinstance(existing.get("steps"), list):
            if model:
                existing["model"] = model
            if message:
                existing["message_preview"] = redact((message or "")[:160], secrets)
            existing["_clock"] = time.time()
            _write_run(home, agent_id, run_id, existing)
            _touch_index(home, agent_id, run_id, existing)
            return
    payload: dict[str, Any] = {
        "id": run_id,
        "agent": agent_id,
        "started": _utc_now(),
        "ended": "",
        "status": "running",
        "model": model,
        "message_preview": redact((message or "")[:160], secrets),
        "steps": [],
        "_clock": time.time(),
    }
    _write_run(home, agent_id, run_id, payload)
    _touch_index(home, agent_id, run_id, payload)


def add_step(
    home: Path,
    agent_id: str,
    run_id: str,
    name: str,
    status: str,
    *,
    detail: str = "",
    model: str = "",
    ms: float | None = None,
    tokens: dict[str, int] | None = None,
    cost: str = "",
    error: str = "",
    secrets: list[str] | None = None,
) -> None:
    if not _RUN_ID.fullmatch(run_id or ""):
        return
    path = _run_path(home, agent_id, run_id)
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    started = float(payload.get("_clock") or time.time())
    step = {
        "at": _utc_now(),
        "name": name,
        "status": status,
        "ms": round(ms if ms is not None else max(0.0, (time.time() - started) * 1000), 1),
    }
    if model:
        step["model"] = model
    if detail:
        step["detail"] = redact(detail, secrets)
    if tokens:
        step["tokens"] = {key: int(value) for key, value in tokens.items() if isinstance(value, int)}
    if cost:
        step["cost"] = redact(cost, secrets)
    if error:
        step["error"] = redact(error, secrets)
    steps = payload.get("steps")
    if not isinstance(steps, list):
        steps = []
    steps.append(step)
    payload["steps"] = steps[-80:]
    payload["_clock"] = time.time()
    _write_run(home, agent_id, run_id, payload)
    _touch_index(home, agent_id, run_id, payload)


def close_tool_step(
    home: Path,
    agent_id: str,
    run_id: str,
    name: str,
    status: str,
    *,
    started: float,
    ended: float,
    ms: float,
    secrets: list[str] | None = None,
) -> None:
    """Fill the running step for this tool with its end time and duration."""
    del secrets
    if not _RUN_ID.fullmatch(run_id or ""):
        return
    path = _run_path(home, agent_id, run_id)
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    steps = payload.get("steps")
    if not isinstance(steps, list):
        steps = []
    target = None
    for step in reversed(steps):
        if isinstance(step, dict) and step.get("name") == name and step.get("status") == "running":
            target = step
            break
    if target is None:
        target = {"name": name, "detail": name}
        steps.append(target)
    target["status"] = status
    target["started"] = datetime.fromtimestamp(started, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    target["ended"] = datetime.fromtimestamp(ended, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    target["at"] = target["ended"]
    target["ms"] = round(max(0.0, ms), 1)
    payload["steps"] = steps[-80:]
    _write_run(home, agent_id, run_id, payload)
    _touch_index(home, agent_id, run_id, payload)


def finish_run(
    home: Path,
    agent_id: str,
    run_id: str,
    *,
    ok: bool,
    error: str = "",
    model: str = "",
    secrets: list[str] | None = None,
) -> None:
    if not _RUN_ID.fullmatch(run_id or ""):
        return
    path = _run_path(home, agent_id, run_id)
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    payload["ended"] = _utc_now()
    payload["status"] = "ok" if ok else "error"
    if model:
        payload["model"] = model
    if error:
        payload["error"] = redact(error, secrets)
    payload.pop("_clock", None)
    _write_run(home, agent_id, run_id, payload)
    _touch_index(home, agent_id, run_id, payload)


def list_runs(home: Path, agent_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    index_path = _index_path(home, agent_id)
    if not index_path.is_file():
        return []
    try:
        rows = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(rows, list):
        return []
    found: list[dict[str, Any]] = []
    for item in rows[: max(1, min(limit, _MAX_RUNS))]:
        if not isinstance(item, dict):
            continue
        run_id = str(item.get("id") or "")
        if not _RUN_ID.fullmatch(run_id):
            continue
        run = load_run(home, agent_id, run_id)
        if run:
            found.append(run)
    return found


def load_run(home: Path, agent_id: str, run_id: str) -> dict[str, Any] | None:
    if not _RUN_ID.fullmatch(run_id or ""):
        return None
    path = _run_path(home, agent_id, run_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    payload.pop("_clock", None)
    return payload


def _write_run(home: Path, agent_id: str, run_id: str, payload: dict[str, Any]) -> None:
    folder = _agent_dir(home, agent_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run_id}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _touch_index(home: Path, agent_id: str, run_id: str, payload: dict[str, Any]) -> None:
    index_path = _index_path(home, agent_id)
    rows: list[dict[str, str]] = []
    if index_path.is_file():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                rows = [item for item in loaded if isinstance(item, dict) and _RUN_ID.fullmatch(str(item.get("id") or ""))]
        except (OSError, json.JSONDecodeError):
            rows = []
    summary = {
        "id": run_id,
        "started": str(payload.get("started") or ""),
        "ended": str(payload.get("ended") or ""),
        "status": str(payload.get("status") or ""),
        "model": str(payload.get("model") or ""),
    }
    rows = [row for row in rows if row.get("id") != run_id]
    rows.insert(0, summary)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(rows[:_MAX_RUNS], indent=2) + "\n", encoding="utf-8")