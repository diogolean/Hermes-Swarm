"""Outbound captains. The connector dials HERDZ; HERDZ never dials the laptop.

Tasks are at-most-once: a poll or websocket takes a queued task and marks it
running. The connector posts the result. A dead connector leaves the task
running so the same side effect is not launched twice.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

from hermes_swarm.bot_agents import _give_to_bot_owner
from hermes_swarm.mcp_tokens import scrub

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}\Z")
_CAPABILITY = re.compile(r"^[A-Za-z0-9_.:-]{1,32}\Z")
_ID = re.compile(r"^(cap|task)_[a-f0-9]{8,24}\Z")
_ONLINE_SECONDS = 45
_MAX_TASKS = 100
_MAX_QUEUE = 20


def _clean_capabilities(values) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [part.strip() for part in values.split(",")]
    if not isinstance(values, list):
        raise ValueError("capabilities must be a list")
    cleaned: list[str] = []
    for item in values[:12]:
        text = str(item or "").strip()
        if not text:
            continue
        if not _CAPABILITY.fullmatch(text):
            raise ValueError("capability names are short tokens")
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


class CaptainHub:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._captains: dict[str, dict] = {}
        self._tasks: dict[str, dict] = {}
        self._waiting: dict[str, int] = {}
        self._load()

    def register(self, token_id: str, name: str, machine: str, capabilities) -> dict:
        label = (name or "").strip()
        if not _NAME.fullmatch(label):
            raise ValueError("captain name must be a short token")
        host = scrub((machine or "").replace("\n", " ").strip())[:80]
        caps = _clean_capabilities(capabilities)
        with self._cv:
            for row in self._captains.values():
                if row["name"] == label and row["token_id"] != token_id:
                    raise ValueError("captain name is in use")
            existing = next((row for row in self._captains.values() if row["name"] == label and row["token_id"] == token_id), None)
            if existing is None:
                existing = {
                    "id": "cap_" + secrets.token_hex(6),
                    "name": label,
                    "token_id": token_id,
                    "machine": host,
                    "capabilities": caps,
                    "last_seen": time.time(),
                    "created_at": time.time(),
                }
                self._captains[existing["id"]] = existing
            else:
                existing["machine"] = host or existing.get("machine") or ""
                existing["capabilities"] = caps or existing.get("capabilities") or []
                existing["last_seen"] = time.time()
            self._save()
            self._cv.notify_all()
            return self._public_captain(existing)

    def enqueue(self, captain: str, prompt: str, title: str = "") -> dict:
        text = (prompt or "").strip()
        if not text:
            raise ValueError("task prompt is empty")
        if len(text) > 8000:
            raise ValueError("task prompt is too long")
        with self._cv:
            row = self._find(captain)
            queued = [item for item in self._tasks.values() if item["captain_id"] == row["id"] and item["status"] == "queued"]
            if len(queued) >= _MAX_QUEUE:
                raise ValueError("captain queue is full")
            task = {
                "id": "task_" + secrets.token_hex(6),
                "captain_id": row["id"],
                "title": scrub((title or text).replace("\n", " ").strip())[:80],
                "prompt": text,
                "status": "queued",
                "result": "",
                "log": "",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            self._tasks[task["id"]] = task
            self._prune()
            self._save()
            self._cv.notify_all()
            return self._public_task(task)

    def poll(self, captain_id: str, token_id: str, timeout: float) -> list[dict]:
        wait = max(1.0, min(float(timeout or 20), 25.0))
        deadline = time.monotonic() + wait
        with self._cv:
            self._require(captain_id, token_id)
            self._captains[captain_id]["last_seen"] = time.time()
            self._waiting[captain_id] = self._waiting.get(captain_id, 0) + 1
            try:
                while True:
                    tasks = self._take(captain_id)
                    if tasks:
                        self._save()
                        return [self._public_task(item) for item in tasks]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._save()
                        return []
                    self._cv.wait(remaining)
            finally:
                self._waiting[captain_id] = max(0, self._waiting.get(captain_id, 1) - 1)
                if captain_id in self._captains:
                    self._captains[captain_id]["last_seen"] = time.time()
                self._save()

    def take_ready(self, captain_id: str, token_id: str) -> list[dict]:
        with self._cv:
            self._require(captain_id, token_id)
            self._captains[captain_id]["last_seen"] = time.time()
            tasks = self._take(captain_id)
            if tasks:
                self._save()
            return [self._public_task(item) for item in tasks]

    def touch(self, captain_id: str, token_id: str, *, persist: bool = False) -> None:
        with self._cv:
            self._require(captain_id, token_id)
            self._captains[captain_id]["last_seen"] = time.time()
            if persist:
                self._save()

    def update(self, captain_id: str, token_id: str, task_id: str, status: str, result: str = "", log: str = "") -> dict:
        chosen = (status or "").strip().lower()
        if chosen not in {"running", "done", "error"}:
            raise ValueError("status must be running, done, or error")
        with self._cv:
            self._require(captain_id, token_id)
            task = self._tasks.get(task_id)
            if task is None or task["captain_id"] != captain_id:
                raise ValueError("task not found")
            task["status"] = chosen
            if result:
                task["result"] = scrub(result)[:32000]
            if log:
                combined = (task.get("log") or "")
                line = scrub(log).replace("\n", " ").strip()[:500]
                if line:
                    combined = (combined + "\n" + line).strip()
                task["log"] = combined[:4000]
            task["updated_at"] = time.time()
            self._captains[captain_id]["last_seen"] = time.time()
            self._save()
            return self._public_task(task)

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            captains = [self._public_captain(row, now=now) for row in self._captains.values()]
            captains.sort(key=lambda item: (item["status"] != "online", item["name"].casefold()))
            tasks = [self._public_task(row) for row in self._tasks.values()]
            tasks.sort(key=lambda item: item["created_at"], reverse=True)
            return {"captains": captains, "tasks": tasks[:_MAX_TASKS]}

    def _find(self, captain: str) -> dict:
        text = (captain or "").strip()
        if text in self._captains:
            return self._captains[text]
        matches = [row for row in self._captains.values() if row["name"] == text]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError("captain not found")
        raise ValueError("captain name is ambiguous; use the captain id")

    def _require(self, captain_id: str, token_id: str) -> dict:
        row = self._captains.get(captain_id)
        if row is None or row.get("token_id") != token_id:
            raise ValueError("captain not found")
        return row

    def _take(self, captain_id: str) -> list[dict]:
        ready = [item for item in self._tasks.values() if item["captain_id"] == captain_id and item["status"] == "queued"]
        ready.sort(key=lambda item: item["created_at"])
        taken = ready[:5]
        now = time.time()
        for item in taken:
            item["status"] = "running"
            item["updated_at"] = now
        return taken

    def _prune(self) -> None:
        if len(self._tasks) <= _MAX_TASKS:
            return
        finished = [item for item in self._tasks.values() if item["status"] in {"done", "error"}]
        finished.sort(key=lambda item: item["updated_at"])
        for item in finished[: len(self._tasks) - _MAX_TASKS]:
            self._tasks.pop(item["id"], None)

    def _public_captain(self, row: dict, *, now: float | None = None) -> dict:
        clock = time.time() if now is None else now
        waiting = self._waiting.get(row["id"], 0) > 0
        online = waiting or (clock - float(row.get("last_seen") or 0)) <= _ONLINE_SECONDS
        return {
            "id": row["id"],
            "name": row["name"],
            "machine": row.get("machine") or "",
            "capabilities": list(row.get("capabilities") or []),
            "status": "online" if online else "offline",
            "last_seen": float(row.get("last_seen") or 0),
        }

    def _public_task(self, row: dict) -> dict:
        return {
            "id": row["id"],
            "captain_id": row["captain_id"],
            "title": row.get("title") or "",
            "prompt": row.get("prompt") or "",
            "status": row.get("status") or "",
            "result": row.get("result") or "",
            "log": row.get("log") or "",
            "created_at": float(row.get("created_at") or 0),
        }

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(loaded, dict):
            return
        for row in loaded.get("captains") or []:
            if isinstance(row, dict) and _ID.fullmatch(str(row.get("id") or "")):
                self._captains[row["id"]] = row
        for row in loaded.get("tasks") or []:
            if isinstance(row, dict) and _ID.fullmatch(str(row.get("id") or "")):
                self._tasks[row["id"]] = row

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"captains": list(self._captains.values()), "tasks": list(self._tasks.values())}
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)
        os.chmod(self.path, 0o600)
        try:
            _give_to_bot_owner(self.path)
        except OSError:
            pass
