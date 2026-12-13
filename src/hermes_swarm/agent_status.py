"""Lightweight per-agent status for the left rail.

Yellow, red, and green dots are decided in the browser from this summary plus
what the operator has already opened. This module only reports run-log state,
pending approvals, and whether a run is still in progress.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hermes_swarm.hermes_skills import is_captain
from hermes_swarm.run_log import list_runs


def summarize(home: Path, agent_ids: list[str], approvals: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    pending = {
        str(item.get("agent_id") or "")
        for item in (approvals or [])
        if isinstance(item, dict) and str(item.get("agent_id") or "")
    }
    rows: dict[str, dict[str, Any]] = {}
    for agent_id in agent_ids:
        name = str(agent_id or "").strip()
        if not name or is_captain(name):
            continue
        latest: dict[str, Any] = {}
        try:
            found = list_runs(home, name, limit=1)
        except OSError:
            found = []
        if found and isinstance(found[0], dict):
            latest = found[0]
        status = str(latest.get("status") or "")
        ended = str(latest.get("ended") or "")
        rows[name] = {
            "running": status == "running",
            "error": status == "error",
            "approval": name in pending,
            "completed_at": ended if status == "ok" else "",
            "ended": ended,
        }
    return rows
