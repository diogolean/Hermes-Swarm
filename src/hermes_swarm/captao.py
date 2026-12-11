"""Telegram messages for the PC captain named captao.

Two entry points, both limited to the allowlisted user:

- ``/captao <text>`` in any HERDZ chat the gateway already stored
- every text message on a separate captain bot, only when that bot's token
  is configured and is not the HERDZ bot token

An offline captain gets one reply and the text is not queued. A finished
task sends the result text only, in at most three Telegram chunks. Logs,
running status, and repeated replies are not sent. The state file remembers
what was already answered so a bot_ui restart does not send it again.

The gateway plugin swallows ``/captao`` (handler returns None) so Hermes does
not answer it. That path returns before the transcript write, so the plugin
also appends ``swarm-bot/captao-inbox.jsonl``. This module reads that spool
and ``/captao`` rows in state.db.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import _give_to_bot_owner
from hermes_swarm.mcp_tokens import scrub

CAPTAIN_NAME = "captao"
PROMPT_LIMIT = 8000
CHUNK_LIMIT = 4000
MAX_CHUNKS = 3
TRUNCATION_NOTE = "\n…(truncated)"
_FINGERPRINT_SECONDS = 120
_LOCK = threading.RLock()
_CAPTAO = re.compile(r"^/captao(?:@\S+)?(?:\s+([\s\S]*))?$", re.IGNORECASE)
_CHAT_ID = re.compile(r"-?\d+\Z")


def telegram_chunks(text: str, *, limit: int = CHUNK_LIMIT, max_chunks: int = MAX_CHUNKS) -> list[str]:
    """Split a result into at most ``max_chunks`` pieces of ``limit`` characters."""
    body = (text or "").strip()
    if not body:
        return []
    if len(body) <= limit:
        return [body]
    chunks: list[str] = []
    rest = body
    for index in range(max_chunks):
        last = index == max_chunks - 1
        if last and len(rest) > limit:
            room = max(0, limit - len(TRUNCATION_NOTE))
            chunks.append((rest[:room].rstrip() + TRUNCATION_NOTE)[:limit])
            break
        chunks.append(rest[:limit])
        rest = rest[limit:]
        if not rest:
            break
    return chunks


def captao_prompt(text: str) -> str | None:
    """The text after ``/captao``, or None when the line is a different message."""
    match = _CAPTAO.match((text or "").strip())
    if not match:
        return None
    return (match.group(1) or "").strip()


def normalize_prompt(text: str) -> str:
    inner = captao_prompt(text)
    if inner is not None:
        return inner
    return (text or "").strip()


def sender_allowed(
    user_id: str,
    chat_id: str,
    allowed: set[str],
    group_chat_ids: set[str],
    *,
    only_chats: set[str] | None = None,
) -> bool:
    """True when the sender is allowlisted and the chat is their DM or a known group.

    ``only_chats`` limits a dedicated bot to the chats named in its env file.
    """
    user = str(user_id or "").strip()
    chat = str(chat_id or "").strip()
    if not allowed or not chat:
        return False
    user_ok = user in allowed or (not user and chat in allowed)
    if not user_ok:
        return False
    if only_chats:
        return chat in only_chats
    if chat == user or chat in allowed:
        return True
    return chat in group_chat_ids


def append_spool(home: Path, record: dict) -> None:
    """Append one /captao handoff. The bot token is not part of the record."""
    path = Path(home) / "swarm-bot" / "captao-inbox.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "user_id": str(record.get("user_id") or ""),
            "chat_id": str(record.get("chat_id") or ""),
            "thread_id": str(record.get("thread_id") or ""),
            "message_id": str(record.get("message_id") or ""),
            "prompt": str(record.get("prompt") or ""),
        },
        ensure_ascii=False,
    )
    with _LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        path.chmod(0o600)
        try:
            _give_to_bot_owner(path)
        except OSError:
            pass


def captain_bot_mode(home: Path) -> str:
    """``off`` when unset, ``conflict`` when the token is the HERDZ bot, else ``on``."""
    token = _env_value(_captain_env_path(home), "CAPTAIN_BOT_TOKEN")
    if not token:
        return "off"
    herdz = _env_value(_telegram_env_path(home), "TELEGRAM_BOT_TOKEN")
    if herdz and len(token) == len(herdz) and hmac.compare_digest(token, herdz):
        return "conflict"
    if herdz and token == herdz:
        return "conflict"
    return "on"


def consume_captao(home: Path, hub, *, send=None, opener=None) -> int:
    """Queue new /captao lines and deliver results that reached done or error."""
    sender = send or (lambda bot, chat, thread, text: _default_send(home, bot, chat, thread, text, opener))
    with _LOCK:
        return _consume(Path(home), hub, sender)


def poll_captain_bot_once(home: Path, hub, *, send=None, opener=None, timeout: float = 0) -> int:
    """Read one getUpdates batch from the separate captain bot. Zero when that bot is off."""
    mode = captain_bot_mode(home)
    if mode != "on":
        return 0
    sender = send or (lambda bot, chat, thread, text: _default_send(home, bot, chat, thread, text, opener))
    opener = opener or urllib.request.urlopen
    token = _env_value(_captain_env_path(home), "CAPTAIN_BOT_TOKEN")
    with _LOCK:
        state = _load_state(Path(home))
        offset = int(state.get("captain_offset") or 0)
        bootstrapped = bool(state.get("captain_bootstrapped"))
    payload = {"timeout": int(timeout), "allowed_updates": ["message"]}
    if offset:
        payload["offset"] = offset
    body = _telegram(token, "getUpdates", payload, opener)
    updates = body.get("result") if isinstance(body, dict) else None
    if not isinstance(updates, list):
        updates = []
    with _LOCK:
        state = _load_state(Path(home))
        if not bootstrapped or not state.get("captain_bootstrapped"):
            state["captain_bootstrapped"] = True
            state["captain_offset"] = _next_offset(updates, int(state.get("captain_offset") or 0))
            _save_state(Path(home), state)
            return 0
        accepted = _accept_updates(hub, state, updates, home=Path(home))
        state["captain_offset"] = _next_offset(updates, int(state.get("captain_offset") or 0))
        _deliver_pending(state, hub)
        _flush(Path(home), sender, state)
        return accepted


def captain_bot_loop(home: Path, hub, *, opener=None) -> None:
    """Poll the separate captain bot until the process exits. A matching HERDZ token stays idle."""
    mode = captain_bot_mode(home)
    if mode == "conflict":
        print("captain bot token matches the HERDZ bot; dedicated mode stays off", file=sys.stderr)
        return
    if mode != "on":
        return
    opener = opener or urllib.request.urlopen
    while True:
        try:
            poll_captain_bot_once(home, hub, opener=opener, timeout=20)
        except Exception as exc:
            token = _env_value(_captain_env_path(home), "CAPTAIN_BOT_TOKEN")
            print(f"captain bot {type(exc).__name__} {_redact(str(exc), token)[:120]}", file=sys.stderr)
            time.sleep(8)


def _consume(home: Path, hub, send) -> int:
    state = _load_state(home)
    accepted = 0
    if not state.get("bootstrapped"):
        _mark_current(home, state)
        state["bootstrapped"] = True
        _save_state(home, state)
        return 0
    allowed, groups = _allowlist(home)
    for item in _spool_new(home, state):
        if _accept(hub, state, item, allowed, groups, bot="herdz"):
            accepted += 1
    from hermes_swarm.hermes_transcript import captao_rows

    for row in captao_rows(home):
        item = {
            "key": row["key"],
            "user_id": row["user_id"],
            "chat_id": row["chat_id"],
            "thread_id": row["thread_id"],
            "message_id": row["message_id"],
            "prompt": row["text"],
        }
        if _accept(hub, state, item, allowed, groups, bot="herdz"):
            accepted += 1
    _deliver_pending(state, hub)
    _flush(home, send, state)
    return accepted


def _accept_updates(hub, state: dict, updates: list, *, home: Path) -> int:
    allowed, groups, only_chats = _captain_allowlist(home)
    accepted = 0
    for update in updates:
        if not isinstance(update, dict):
            continue
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if sender.get("is_bot"):
            continue
        text = str(message.get("text") or message.get("caption") or "")
        item = {
            "key": "",
            "user_id": str(sender.get("id") or ""),
            "chat_id": str(chat.get("id") or ""),
            "thread_id": str(message.get("message_thread_id") or ""),
            "message_id": str(message.get("message_id") or update.get("update_id") or ""),
            "prompt": text,
            "empty_label": "Send a text message.",
        }
        if _accept(hub, state, item, allowed, groups, bot="captain", only_chats=only_chats):
            accepted += 1
    return accepted


def _accept(
    hub,
    state: dict,
    item: dict,
    allowed: set[str],
    groups: set[str],
    *,
    bot: str,
    only_chats: set[str] | None = None,
) -> bool:
    prompt = normalize_prompt(str(item.get("prompt") or ""))
    chat_id = str(item.get("chat_id") or "")
    user_id = str(item.get("user_id") or "")
    message_id = str(item.get("message_id") or "")
    key = f"tg:{chat_id}:{message_id}" if message_id else str(item.get("key") or "")
    if not key:
        key = "anon:" + hashlib.sha256(f"{user_id}\n{chat_id}\n{prompt}".encode()).hexdigest()[:16]
    fingerprint = f"{user_id}\n{chat_id}\n{item.get('thread_id') or ''}\n{prompt}"
    now = time.time()
    if _duplicate(state, key, message_id, fingerprint, now):
        return False
    event = {
        "phase": "done",
        "task_id": "",
        "chat_id": chat_id,
        "thread_id": str(item.get("thread_id") or ""),
        "bot": bot,
        "message_id": message_id,
        "fp": fingerprint,
        "at": now,
    }
    state["events"][key] = event
    if not sender_allowed(user_id, chat_id, allowed, groups, only_chats=only_chats):
        return False
    if not prompt:
        event["out"] = str(item.get("empty_label") or "Send /captao and the message.")
        return True
    if len(prompt) > PROMPT_LIMIT:
        event["out"] = "That message is longer than 8000 characters."
        return True
    if not _captain_online(hub):
        event["out"] = "captain captao is offline"
        return True
    try:
        task = hub.enqueue(CAPTAIN_NAME, prompt, "telegram")
    except ValueError as exc:
        text = str(exc)
        if "full" in text:
            event["out"] = "captain captao queue is full"
        elif "not found" in text:
            event["out"] = "captain captao is offline"
        else:
            event["out"] = "captain captao did not accept the message"
        return True
    event["phase"] = "pending"
    event["task_id"] = str(task.get("id") or "")
    return True


def _deliver_pending(state: dict, hub) -> None:
    """Attach result text to finished tasks. The caller saves that before Telegram sends it."""
    for event in state["events"].values():
        if event.get("phase") != "pending" or event.get("out"):
            continue
        task_id = str(event.get("task_id") or "")
        task = _task(hub, task_id)
        if task is None:
            event["phase"] = "done"
            event["at"] = time.time()
            event["out"] = "captain task is gone"
            continue
        status = str(task.get("status") or "")
        if status not in {"done", "error"}:
            continue
        event["phase"] = "done"
        event["at"] = time.time()
        event["out"] = _result_text(task)


def _flush(home: Path, send, state: dict) -> None:
    """Remember the reply, then send it. A restart after the save does not send it again."""
    batch: list[tuple[dict, str]] = []
    for event in state["events"].values():
        if "out" not in event:
            continue
        batch.append((event, str(event.pop("out") or "")))
        event["phase"] = "done"
        event["at"] = time.time()
    _save_state(home, state)
    for event, text in batch:
        _reply(send, event, text)


def _reply(send, event: dict, text: str) -> None:
    chunks = telegram_chunks(text) or ["captain finished with no text"]
    try:
        for chunk in chunks:
            send(str(event.get("bot") or "herdz"), str(event.get("chat_id") or ""), str(event.get("thread_id") or ""), chunk)
    except Exception as exc:
        print(f"captao telegram {type(exc).__name__}", file=sys.stderr)


def _result_text(task: dict) -> str:
    result = scrub(str(task.get("result") or "")).strip()
    status = str(task.get("status") or "")
    if result:
        return result
    if status == "error":
        return "captain error"
    return "captain finished with no text"


def _duplicate(state: dict, key: str, message_id: str, fingerprint: str, now: float) -> bool:
    events = state["events"]
    if key in events:
        return True
    for event in events.values():
        if event.get("fp") != fingerprint:
            continue
        other = str(event.get("message_id") or "")
        if message_id and other and message_id != other:
            continue
        if event.get("phase") == "pending":
            return True
        if now - float(event.get("at") or 0) < _FINGERPRINT_SECONDS:
            return True
    return False


def _mark_current(home: Path, state: dict) -> None:
    """Remember lines that already exist so the first start does not replay them."""
    from hermes_swarm.hermes_transcript import captao_rows

    now = time.time()
    for row in captao_rows(home):
        message_id = row["message_id"]
        chat_id = row["chat_id"]
        key = f"tg:{chat_id}:{message_id}" if message_id else row["key"]
        prompt = normalize_prompt(row["text"])
        state["events"][key] = {
            "phase": "done",
            "task_id": "",
            "chat_id": chat_id,
            "thread_id": row["thread_id"],
            "bot": "herdz",
            "message_id": message_id,
            "fp": f"{row['user_id']}\n{chat_id}\n{row['thread_id']}\n{prompt}",
            "at": now,
        }
    lines = _spool_lines(home)
    state["spool_lines"] = len(lines)
    for index, item in enumerate(lines):
        if not isinstance(item, dict):
            continue
        message_id = str(item.get("message_id") or "")
        chat_id = str(item.get("chat_id") or "")
        key = f"tg:{chat_id}:{message_id}" if message_id else f"spool:{index}"
        prompt = normalize_prompt(str(item.get("prompt") or ""))
        state["events"].setdefault(
            key,
            {
                "phase": "done",
                "task_id": "",
                "chat_id": chat_id,
                "thread_id": str(item.get("thread_id") or ""),
                "bot": "herdz",
                "message_id": message_id,
                "fp": f"{item.get('user_id') or ''}\n{chat_id}\n{item.get('thread_id') or ''}\n{prompt}",
                "at": now,
            },
        )


def _spool_new(home: Path, state: dict) -> list[dict]:
    lines = _spool_lines(home)
    start = int(state.get("spool_lines") or 0)
    if start > len(lines):
        start = 0
    fresh = []
    for index, item in enumerate(lines[start:], start=start):
        if not isinstance(item, dict):
            continue
        message_id = str(item.get("message_id") or "")
        chat_id = str(item.get("chat_id") or "")
        copied = dict(item)
        copied["key"] = f"tg:{chat_id}:{message_id}" if message_id else f"spool:{index}"
        fresh.append(copied)
    state["spool_lines"] = len(lines)
    return fresh


def _spool_lines(home: Path) -> list:
    path = home / "swarm-bot" / "captao-inbox.jsonl"
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _captain_online(hub) -> bool:
    snap = hub.snapshot()
    for row in snap.get("captains") or []:
        if row.get("name") == CAPTAIN_NAME and row.get("status") == "online":
            return True
    return False


def _task(hub, task_id: str) -> dict | None:
    if not task_id:
        return None
    for row in hub.snapshot().get("tasks") or []:
        if row.get("id") == task_id:
            return row
    return None


def _allowlist(home: Path) -> tuple[set[str], set[str]]:
    env = _read_env(_telegram_env_path(home))
    allowed = {part.strip() for part in env.get("TELEGRAM_ALLOWED_USER_IDS", "").split(",") if part.strip()}
    groups = {env.get("TELEGRAM_CHAT_ID", "").strip()} - {""}
    return allowed, groups


def _captain_allowlist(home: Path) -> tuple[set[str], set[str], set[str]]:
    allowed, groups = _allowlist(home)
    env = _read_env(_captain_env_path(home))
    override = {part.strip() for part in env.get("CAPTAIN_BOT_ALLOWED_USER_IDS", "").split(",") if part.strip()}
    if override:
        allowed = override
    extra = env.get("CAPTAIN_BOT_CHAT_ID", "").strip()
    only = {extra} if extra else set()
    return allowed, groups, only


def _state_path(home: Path) -> Path:
    return home / "swarm-bot" / "captao-state.json"


def _load_state(home: Path) -> dict:
    path = _state_path(home)
    state = {"bootstrapped": False, "captain_bootstrapped": False, "captain_offset": 0, "spool_lines": 0, "events": {}}
    if not path.is_file():
        return state
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return state
    if not isinstance(loaded, dict):
        return state
    events = loaded.get("events") if isinstance(loaded.get("events"), dict) else {}
    state.update(
        bootstrapped=bool(loaded.get("bootstrapped")),
        captain_bootstrapped=bool(loaded.get("captain_bootstrapped")),
        captain_offset=int(loaded.get("captain_offset") or 0),
        spool_lines=int(loaded.get("spool_lines") or 0),
        events={str(key): value for key, value in events.items() if isinstance(value, dict)},
    )
    return state


def _save_state(home: Path, state: dict) -> None:
    events = state["events"]
    if len(events) > 500:
        done = [key for key, value in events.items() if value.get("phase") != "pending"]
        done.sort(key=lambda key: float(events[key].get("at") or 0))
        for key in done[: len(events) - 500]:
            events.pop(key, None)
    path = _state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    os.chmod(path, 0o600)
    try:
        _give_to_bot_owner(path)
    except OSError:
        pass


def _next_offset(updates: list, current: int) -> int:
    highest = current
    for update in updates:
        if isinstance(update, dict) and isinstance(update.get("update_id"), int):
            highest = max(highest, update["update_id"] + 1)
    return highest


def _default_send(home: Path, bot: str, chat_id: str, thread_id: str, text: str, opener) -> None:
    opener = opener or urllib.request.urlopen
    token = _bot_token(home, bot)
    if not token or not chat_id or not str(text or "").strip():
        return
    hidden = _hide(text, token)
    payload: dict = {"chat_id": int(chat_id) if _CHAT_ID.fullmatch(str(chat_id)) else chat_id, "text": hidden[:CHUNK_LIMIT]}
    if thread_id and str(thread_id).isdigit() and int(thread_id) > 0 and str(chat_id).startswith("-"):
        payload["message_thread_id"] = int(thread_id)
    _telegram(token, "sendMessage", payload, opener)


def _bot_token(home: Path, bot: str) -> str:
    if bot == "captain":
        return _env_value(_captain_env_path(home), "CAPTAIN_BOT_TOKEN")
    return _env_value(_telegram_env_path(home), "TELEGRAM_BOT_TOKEN")


def _telegram(token: str, method: str, payload: dict, opener) -> dict:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=30) as response:
            raw = response.read()
    except Exception as exc:
        raise RuntimeError(_redact(str(exc), token) or "telegram request failed") from None
    if token.encode() in raw:
        raw = raw.replace(token.encode(), b"[redacted]")
    try:
        body = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("telegram request failed") from exc
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError("telegram send rejected")
    return body


def _hide(text: str, token: str) -> str:
    hidden = scrub(text)
    return _redact(hidden, token)


def _redact(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "[redacted]")
    return text


def _telegram_env_path(home: Path) -> Path:
    return Path(os.environ.get("HERMES_SWARM_TELEGRAM_ENV", str(home / "secrets" / "telegram.env")))


def _captain_env_path(home: Path) -> Path:
    return Path(os.environ.get("HERMES_SWARM_CAPTAIN_BOT_ENV", str(home / "secrets" / "captain-bot.env")))


def _env_value(path: Path, name: str) -> str:
    return _read_env(path).get(name, "").strip().strip("'\"")


def _read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values
