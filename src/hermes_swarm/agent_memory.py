"""Durable rolling memory for persistent HERDZ agents."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
import threading
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def memory_path(home: Path, agent_id: str) -> Path:
    safe = re.sub(r"[^a-z0-9._-]+", "-", (agent_id or "agent").strip().lower()) or "agent"
    return Path(home) / "swarm-bot" / "agent-memory" / f"{safe}.json"


def load_memory(home: Path, agent_id: str) -> dict[str, Any]:
    path = memory_path(home, agent_id)
    if not path.is_file():
        return {"agent": agent_id, "facts": [], "turns": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"agent": agent_id, "facts": [], "turns": []}
    if not isinstance(raw, dict):
        return {"agent": agent_id, "facts": [], "turns": []}
    return {
        "agent": agent_id,
        "facts": [row for row in (raw.get("facts") or []) if isinstance(row, dict)],
        "turns": [row for row in (raw.get("turns") or []) if isinstance(row, dict)],
    }


def save_memory(home: Path, agent_id: str, memory: dict[str, Any]) -> None:
    path = memory_path(home, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(memory, indent=2) + "\n", encoding="utf-8")


def _related(stop: str, fact: str) -> bool:
    stop_l = stop.casefold()
    fact_l = fact.casefold()
    if fact_l in stop_l or stop_l in fact_l:
        return True
    words = [word for word in re.findall(r"[a-z0-9-]{6,}", fact_l)]
    return any(word in stop_l for word in words)


def _mode(text: str) -> str:
    lowered = text.casefold()
    if re.search(r"\b(stop|cancel|forget|drop)\b", lowered):
        return "stop"
    if re.search(r"\b(change|update|instead|override|correct)\b", lowered):
        return "modify"
    return "add"


def append_turn(home: Path, agent_id: str, text: str, *, role: str = "user") -> dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        return load_memory(home, agent_id)
    with _LOCK:
        return _append_turn_locked(home, agent_id, clean, role=role)


def _append_turn_locked(home: Path, agent_id: str, clean: str, *, role: str) -> dict[str, Any]:
    memory = load_memory(home, agent_id)
    memory["turns"].append({"ts": utc_now(), "role": role, "text": clean[:4000]})
    memory["turns"] = memory["turns"][-80:]
    if role == "user":
        mode = _mode(clean)
        if mode == "stop":
            memory["facts"] = [
                fact
                for fact in memory["facts"]
                if not _related(clean, str(fact.get("text") or ""))
            ]
            memory["facts"].append({"ts": utc_now(), "mode": "stop", "text": clean[:1000]})
        elif mode == "modify":
            memory["facts"].append({"ts": utc_now(), "mode": "modify", "text": clean[:1000]})
        else:
            memory["facts"].append({"ts": utc_now(), "mode": "add", "text": clean[:1000]})
        memory["facts"] = memory["facts"][-60:]
    save_memory(home, agent_id, memory)
    return memory


def reconcile(memory: dict[str, Any]) -> dict[str, Any]:
    active: list[str] = []
    stopped: list[str] = []
    for fact in memory.get("facts") or []:
        text = str(fact.get("text") or "").strip()
        mode = str(fact.get("mode") or "add")
        if not text:
            continue
        if mode == "stop":
            stopped.append(text)
            active = [item for item in active if not _related(text, item)]
            continue
        if mode == "modify":
            active.append(text)
            continue
        if text not in active:
            active.append(text)
    return {"active": active, "stopped": stopped, "turn_count": len(memory.get("turns") or [])}


def digest(home: Path | None, agent_id: str) -> str:
    if home is None or not agent_id:
        return ""
    memory = load_memory(Path(home), agent_id)
    matrix = reconcile(memory)
    if not matrix["active"] and not matrix["stopped"]:
        return ""
    lines = [
        "Cumulative agent memory (reconciled; earlier instructions still apply unless explicitly changed or stopped):",
        "Active facts:",
    ]
    lines.extend([f"- {item}" for item in matrix["active"][-20:]] or ["- None."])
    if matrix["stopped"]:
        lines.append("Stopped / overridden:")
        lines.extend([f"- {item}" for item in matrix["stopped"][-10:]])
    return "\n".join(lines)
