#!/usr/bin/env python3
"""Create the agent forum topics and pin each one to a Hermes profile.

The bot token is read from the env file and is never printed. Stdout contains
the numeric chat id and the topic thread ids only.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from hermes_swarm.telegram_topics import (
    GENERAL_THREAD_ID,
    TOPIC_TITLES,
    TelegramPlanError,
    create_missing_topics,
    discover_group_chat_id,
    harvest_created_topics,
    credential_env,
    hermes_env,
    install_routes,
    merge_env,
    parse_chat_id,
    parse_user_ids,
    profile_routes,
    sync_topic_ids,
    telegram_method,
)


def _load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key] = value
    return env


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.stat() if path.exists() else None
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    if previous is not None:
        os.chown(path, previous.st_uid, previous.st_gid)


def _save_state(path: Path, chat_id: str, topics: dict[str, str]) -> None:
    _write_private(path, json.dumps({"chat_id": chat_id, "topics": topics}, indent=2) + "\n")


def main() -> int:
    env_path = Path(os.environ.get("HERMES_SWARM_TELEGRAM_ENV", "/srv/hermes/secrets/telegram.env"))
    state_path = Path(os.environ.get("HERMES_SWARM_TOPIC_STATE", "/srv/hermes/telegram-topics.json"))
    config_path = Path(os.environ.get("HERMES_SWARM_CONFIG", "/srv/hermes/config.yaml"))
    home_env = Path(os.environ.get("HERMES_SWARM_HOME_ENV", "/srv/hermes/.env"))
    process_env = Path(os.environ.get("HERMES_SWARM_PROCESS_ENV", "/srv/hermes/secrets/hermes.env"))
    if not env_path.is_file():
        print("TELEGRAM_BOT_TOKEN is not on this host")
        return 0
    source = _load_env(env_path)
    users = parse_user_ids(source.get("TELEGRAM_ALLOWED_USER_IDS", ""))
    token = source.get("TELEGRAM_BOT_TOKEN", "")
    if not token.strip():
        raise TelegramPlanError("TELEGRAM_BOT_TOKEN is empty")

    state: dict = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    updates = telegram_method(
        token,
        "getUpdates",
        {"timeout": 0, "allowed_updates": ["message", "edited_message", "my_chat_member", "chat_member"]},
    )
    hinted = source.get("TELEGRAM_CHAT_ID", "").strip() or str(state.get("chat_id") or "")
    chat_id = discover_group_chat_id(updates) or (parse_chat_id(hinted) if hinted else "")
    if not chat_id:
        # Keep the gateway able to accept the allowed user while the chat id is still unknown.
        partial = credential_env(token, users)
        for path in (home_env, process_env):
            previous = path.read_text(encoding="utf-8") if path.is_file() else ""
            _write_private(path, merge_env(previous, partial))
        print(f"telegram plan has {len(users)} allowed users; no group chat id yet")
        return 0
    chat = telegram_method(token, "getChat", {"chat_id": int(chat_id)})
    info = chat.get("result") or {}
    is_forum = info.get("is_forum") is True
    harvested = harvest_created_topics(updates)
    existing = dict(state.get("topics") or {})
    existing.update(harvested)
    current, missing = sync_topic_ids(existing, is_forum=is_forum)

    accum = dict(current)

    def create(name: str) -> str:
        # Thread 1 is the built-in General tab. createForumTopic would add a second one.
        if name in {"General", "Cadu", "HERDZ", TOPIC_TITLES["general"]}:
            thread_id = "1"
        else:
            created = telegram_method(token, "createForumTopic", {"chat_id": int(chat_id), "name": name})
            result = created.get("result") or {}
            thread_id = str(result.get("message_thread_id") or "")
        accum[name] = thread_id
        _save_state(state_path, chat_id, accum)
        return thread_id

    topics = create_missing_topics(current, missing, create)
    if is_forum:
        general_title = TOPIC_TITLES["general"]
        for legacy in ("Cadu", "General"):
            if legacy in topics and general_title not in topics:
                topics[general_title] = topics.pop(legacy)
        topics.setdefault(general_title, GENERAL_THREAD_ID)
        try:
            telegram_method(
                token,
                "editForumTopic",
                {"chat_id": int(chat_id), "message_thread_id": int(GENERAL_THREAD_ID), "name": general_title},
            )
        except TelegramPlanError:
            pass
    _save_state(state_path, chat_id, topics)
    if is_forum:
        routes = profile_routes(chat_id, topics, users)
    else:
        routes = [
            {"name": "general", "platform": "telegram", "profile": "general", "chat_id": chat_id},
            *[
                {"name": f"dm-{user_id}", "platform": "telegram", "profile": "general", "chat_id": user_id}
                for user_id in users
            ],
        ]
    updated_config = install_routes(config_path.read_text(encoding="utf-8"), routes)
    if updated_config != config_path.read_text(encoding="utf-8"):
        config_path.write_text(updated_config, encoding="utf-8")
    merged = hermes_env(token, users, chat_id)
    for path in (home_env, process_env):
        previous = path.read_text(encoding="utf-8") if path.is_file() else ""
        _write_private(path, merge_env(previous, merged))
    source["TELEGRAM_CHAT_ID"] = chat_id
    _write_private(env_path, "\n".join(f"{key}={value}" for key, value in source.items()) + "\n")
    group_texts = 0
    dm_texts = 0
    threads: set[str] = set()
    for item in updates.get("result") or []:
        if not isinstance(item, dict):
            continue
        message = item.get("message") or {}
        if not isinstance(message, dict) or not message.get("text"):
            continue
        chat_type = (message.get("chat") or {}).get("type")
        if chat_type == "private":
            dm_texts += 1
        elif chat_type in {"group", "supergroup"}:
            group_texts += 1
            threads.add(str(message.get("message_thread_id") or "1"))
    ordered = " ".join(
        f"{name}={topics[name]}"
        for name in (TOPIC_TITLES["general"], "Developer", "Research", "Automation", "Media", "UI Reverse")
        if name in topics
    )
    print(
        f"telegram chat_id {chat_id} forum {str(is_forum).lower()} users {len(users)} "
        f"topics {ordered} pending_group_texts {group_texts} pending_threads {','.join(sorted(threads)) or '-'} "
        f"pending_dm_texts {dm_texts}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TelegramPlanError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
