"""Plan the native Hermes Telegram forum without calling Telegram.

Hermes Agent already stores a session per message_thread_id and can pin a
thread to a profile with gateway.profile_routes. This module only decides the
allowlist, the topic map, and the routes. It does not log tokens.
"""

from __future__ import annotations

from typing import Any, Mapping

AGENTS = ("general", "developer", "research", "automation", "media")
GENERAL_THREAD_ID = "1"


class TelegramPlanError(ValueError):
    """The Telegram plan cannot be applied."""


def parse_user_ids(raw: str) -> tuple[str, ...]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise TelegramPlanError("TELEGRAM_ALLOWED_USER_IDS is empty")
    if any(part in {"*", "all"} for part in parts):
        raise TelegramPlanError("TELEGRAM_ALLOWED_USER_IDS cannot allow everyone")
    if any(not part.isdigit() for part in parts):
        raise TelegramPlanError("TELEGRAM_ALLOWED_USER_IDS must be numeric user ids")
    return tuple(dict.fromkeys(parts))


def parse_chat_id(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise TelegramPlanError("TELEGRAM_CHAT_ID is empty")
    if value in {"*", "all"}:
        raise TelegramPlanError("TELEGRAM_CHAT_ID cannot allow every chat")
    body = value[1:] if value.startswith("-") else value
    if not body.isdigit():
        raise TelegramPlanError("TELEGRAM_CHAT_ID must be a numeric chat id")
    return value


def hermes_env(token: str, user_ids: tuple[str, ...], chat_id: str) -> dict[str, str]:
    if not token.strip():
        raise TelegramPlanError("TELEGRAM_BOT_TOKEN is empty")
    allowed = ",".join(user_ids)
    return {
        "TELEGRAM_BOT_TOKEN": token.strip(),
        "TELEGRAM_ALLOWED_USERS": allowed,
        "TELEGRAM_GROUP_ALLOWED_USERS": allowed,
        "TELEGRAM_GROUP_ALLOWED_CHATS": chat_id,
        "GATEWAY_ALLOW_ALL_USERS": "false",
    }


def discover_forum_chat_id(updates: Mapping[str, Any]) -> str | None:
    """Return the numeric id of the first forum supergroup in a getUpdates payload."""
    found: list[str] = []
    for item in updates.get("result") or []:
        if not isinstance(item, dict):
            continue
        message = item.get("message") or item.get("channel_post") or {}
        if not isinstance(message, dict):
            continue
        chat = message.get("chat") or {}
        if not isinstance(chat, dict):
            continue
        if chat.get("type") == "supergroup" and chat.get("is_forum") is True and "id" in chat:
            found.append(str(chat["id"]))
    unique = tuple(dict.fromkeys(found))
    if len(unique) == 1:
        return unique[0]
    return None


def topics_to_create(existing_names: set[str]) -> tuple[str, ...]:
    """General is the built-in forum topic. Create the other agent topics once."""
    return tuple(name.title() for name in AGENTS if name != "general" and name.title() not in existing_names)


def profile_routes(chat_id: str, topic_ids: Mapping[str, str], user_ids: tuple[str, ...]) -> list[dict[str, str]]:
    """Pin each agent topic, and private chats from allowed users, to a profile."""
    routes: list[dict[str, str]] = []
    for name in AGENTS:
        thread_id = GENERAL_THREAD_ID if name == "general" else topic_ids.get(name, "")
        if not thread_id:
            raise TelegramPlanError(f"missing topic id for {name}")
        routes.append(
            {
                "name": name,
                "platform": "telegram",
                "profile": name,
                "chat_id": chat_id,
                "thread_id": thread_id,
            }
        )
    for user_id in user_ids:
        routes.append(
            {
                "name": f"dm-{user_id}",
                "platform": "telegram",
                "profile": "general",
                "chat_id": user_id,
            }
        )
    return routes


def merge_env(text: str, updates: Mapping[str, str]) -> str:
    """Replace named assignments. Values are written, never returned separately."""
    lines = text.splitlines()
    seen: set[str] = set()
    rewritten: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0] if "=" in line and not line.startswith("#") else ""
        if key in updates:
            rewritten.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            rewritten.append(line)
    for key, value in updates.items():
        if key not in seen:
            rewritten.append(f"{key}={value}")
    trailer = "\n" if text.endswith("\n") or not text else "\n"
    return "\n".join(rewritten) + trailer
