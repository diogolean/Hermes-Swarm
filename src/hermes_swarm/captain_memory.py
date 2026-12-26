"""Cumulative Captain mission ledger and reconciled brief."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
import threading
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()

MODES = ("add", "modify", "stop", "override")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def memory_root(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home) / "swarm-bot" / "captain-memory"
    swarm = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm:
        return Path(swarm) / "swarm-bot" / "captain-memory"
    return Path("/srv/hermes/swarm-bot/captain-memory")


def _slug(project: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (project or "mission").strip().lower()).strip("-")
    return text or "mission"


def ledger_path(home: Path | None, project: str) -> Path:
    return memory_root(home) / _slug(project) / "ledger.json"


def brief_path(home: Path | None, project: str) -> Path:
    return memory_root(home) / _slug(project) / "MISSION_BRIEF.md"


def detect_mode(text: str, explicit: str = "") -> str:
    mode = (explicit or "").strip().lower()
    if mode in MODES:
        return mode
    lowered = (text or "").strip().lower()
    if re.search(r"\b(stop|cancel|drop|remove)\b", lowered):
        return "stop"
    if re.search(r"\b(override|replace|instead)\b", lowered):
        return "override"
    if re.search(r"\b(change|update|modify|revise)\b", lowered):
        return "modify"
    return "add"


def load_ledger(home: Path | None, project: str = "mission") -> dict[str, Any]:
    path = ledger_path(home, project)
    if not path.is_file():
        return {"project": project, "entries": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"project": project, "entries": []}
    if not isinstance(raw, dict):
        return {"project": project, "entries": []}
    entries = raw.get("entries") if isinstance(raw.get("entries"), list) else []
    return {"project": str(raw.get("project") or project), "entries": [row for row in entries if isinstance(row, dict)]}


def save_ledger(home: Path | None, project: str, ledger: dict[str, Any]) -> None:
    path = ledger_path(home, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    brief_path(home, project).write_text(render_brief(reconcile(ledger)), encoding="utf-8")


def append_instruction(
    home: Path | None,
    text: str,
    *,
    project: str = "mission",
    mode: str = "",
    source: str = "user",
) -> dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        raise ValueError("instruction is required")
    with _LOCK:
        return _append_locked(home, clean, project=project, mode=mode, source=source)


def _append_locked(home: Path | None, clean: str, *, project: str, mode: str, source: str) -> dict[str, Any]:
    ledger = load_ledger(home, project)
    entry = {
        "ts": utc_now(),
        "mode": detect_mode(clean, mode),
        "text": clean[:4000],
        "source": source,
    }
    ledger["project"] = project
    ledger.setdefault("entries", []).append(entry)
    save_ledger(home, project, ledger)
    matrix = reconcile(ledger)
    return {"ok": True, "entry": entry, "matrix": matrix, "brief": render_brief(matrix)}


def reconcile(ledger: dict[str, Any]) -> dict[str, Any]:
    entries = [row for row in (ledger.get("entries") or []) if isinstance(row, dict)]
    objective = ""
    requirements: list[str] = []
    overrides: list[str] = []
    stopped: list[str] = []
    latest: list[str] = []
    for row in entries:
        text = str(row.get("text") or "").strip()
        mode = str(row.get("mode") or "add")
        if not text:
            continue
        latest.append(text)
        if mode == "stop":
            stopped.append(text)
            requirements = [item for item in requirements if item.casefold() not in text.casefold() and text.casefold() not in item.casefold()]
            continue
        if mode in {"override", "modify"}:
            overrides.append(text)
            if not objective:
                objective = text
            else:
                requirements = [item for item in requirements if item != objective]
                requirements.append(text)
            continue
        if not objective:
            objective = text
        elif text not in requirements and text != objective:
            requirements.append(text)
    return {
        "project": ledger.get("project") or "mission",
        "core_objective": objective,
        "active_requirements": requirements,
        "overrides": overrides,
        "stops": stopped,
        "latest_additions": latest[-5:],
        "entry_count": len(entries),
    }


def render_brief(matrix: dict[str, Any]) -> str:
    lines = [
        f"# Mission Brief · {matrix.get('project') or 'mission'}",
        "",
        "## Core Objective",
        str(matrix.get("core_objective") or "No objective recorded yet."),
        "",
        "## Active Requirements",
    ]
    reqs = matrix.get("active_requirements") or []
    lines.extend([f"- {item}" for item in reqs] or ["- None yet."])
    lines.extend(["", "## Explicit Overrides / Stops"])
    stops = list(matrix.get("overrides") or []) + list(matrix.get("stops") or [])
    lines.extend([f"- {item}" for item in stops] or ["- None."])
    lines.extend(["", "## Latest Additions"])
    latest = matrix.get("latest_additions") or []
    lines.extend([f"- {item}" for item in latest] or ["- None."])
    lines.append("")
    return "\n".join(lines)


def candidate_homes(home: Path | None = None) -> list[Path | None]:
    homes: list[Path | None] = []
    if home is not None:
        homes.append(Path(home))
    for key in ("HERMES_HOME", "HERMES_SWARM_HOME"):
        value = os.environ.get(key, "").strip()
        if value:
            path = Path(value)
            if path not in homes:
                homes.append(path)
    if None not in homes:
        homes.append(None)
    return homes


def brief_for_prompt(home: Path | None, project: str = "mission") -> str:
    for candidate in candidate_homes(home):
        for name in (project, "mission"):
            ledger = load_ledger(candidate, name)
            if ledger.get("entries"):
                return render_brief(reconcile(ledger))
    return ""


def inspect(home: Path | None, project: str = "mission") -> dict[str, Any]:
    ledger = load_ledger(home, project)
    matrix = reconcile(ledger)
    return {
        "project": project,
        "ledger": ledger,
        "matrix": matrix,
        "brief": render_brief(matrix),
        "brief_path": str(brief_path(home, project)),
    }
