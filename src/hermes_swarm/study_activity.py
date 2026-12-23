"""UI Reverse study liveness — heartbeat file, not process name guesses."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

STALE_SECONDS = 180
_HEARTBEAT = "ui-reverse-study-heartbeat.json"


def heartbeat_path(home: Path) -> Path:
    return home / "swarm-bot" / _HEARTBEAT


def touch_study(home: Path, *, phase: str = "running", detail: str = "") -> None:
    path = heartbeat_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": time.time(),
        "pid": os.getpid(),
        "phase": phase,
        "detail": detail[:240],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def clear_study(home: Path) -> None:
    path = heartbeat_path(home)
    if path.is_file():
        path.unlink()


def read_study(home: Path) -> dict[str, Any]:
    path = heartbeat_path(home)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def heartbeat_age(home: Path) -> float | None:
    payload = read_study(home)
    if not payload:
        return None
    return max(0.0, time.time() - float(payload.get("updated_at") or 0))


def study_is_live(home: Path | None, memory_state: dict[str, Any] | None) -> bool:
    """True only when memory says running and heartbeat is fresh."""
    state = memory_state or {}
    if state.get("state") != "running":
        return False
    if home is None:
        return False
    age = heartbeat_age(home)
    if age is None:
        return False
    return age <= STALE_SECONDS


def reconcile_stale_study(home: Path, memory_state: dict[str, Any]) -> str:
    """Reset orphan 'running' state. Returns a short reason when cleared."""
    if memory_state.get("state") != "running":
        clear_study(home)
        return ""
    age = heartbeat_age(home)
    if age is not None and age <= STALE_SECONDS:
        return ""
    stale_for = int(age or 999999)
    memory_state.clear()
    memory_state.update({"state": "idle"})
    clear_study(home)
    return f"stale study heartbeat ({stale_for}s); cleared orphan running state"


def deploy_should_skip_bot_restart(home: Path | None) -> tuple[bool, str]:
    """For operators/scripts: do not match gateway-ui-reverse process names."""
    if home is None:
        return False, ""
    payload = read_study(home)
    age = heartbeat_age(home)
    if payload and age is not None and age <= STALE_SECONDS:
        return True, f"ui-reverse study heartbeat active ({int(age)}s ago)"
    from hermes_swarm.hermes_skills import chat_turn_is_live

    live, why = chat_turn_is_live(home)
    if live:
        return True, why
    return False, ""