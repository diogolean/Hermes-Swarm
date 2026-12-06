"""Plan the native Hermes Telegram forum without calling Telegram.

Hermes Agent already stores a session per message_thread_id and can pin a
thread to a profile with gateway.profile_routes. This module only decides the
allowlist, the topic map, and the routes. It does not log tokens.
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any, Mapping

AGENTS = ("general", "developer", "research", "automation", "media", "ui-reverse")
TOPIC_TITLES = {
    "general": "General",
    "developer": "Developer",
    "research": "Research",
    "automation": "Automation",
    "media": "Media",
    "ui-reverse": "UI Reverse",
}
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


def credential_env(token: str, user_ids: tuple[str, ...]) -> dict[str, str]:
    """Allowlist env that can be installed before a group chat id is known."""
    if not token.strip():
        raise TelegramPlanError("TELEGRAM_BOT_TOKEN is empty")
    allowed = ",".join(user_ids)
    return {
        "TELEGRAM_BOT_TOKEN": token.strip(),
        "TELEGRAM_ALLOWED_USERS": allowed,
        "TELEGRAM_GROUP_ALLOWED_USERS": allowed,
        "GATEWAY_ALLOW_ALL_USERS": "false",
    }


def hermes_env(token: str, user_ids: tuple[str, ...], chat_id: str) -> dict[str, str]:
    if not token.strip():
        raise TelegramPlanError("TELEGRAM_BOT_TOKEN is empty")
    env = credential_env(token, user_ids)
    env["TELEGRAM_GROUP_ALLOWED_CHATS"] = parse_chat_id(chat_id)
    return env


def _walk_chats(updates: Mapping[str, Any]):
    for item in updates.get("result") or []:
        if not isinstance(item, dict):
            continue
        for key in ("message", "edited_message", "channel_post", "my_chat_member", "chat_member"):
            body = item.get(key) or {}
            if not isinstance(body, dict):
                continue
            chat = body.get("chat") or {}
            if isinstance(chat, dict) and "id" in chat:
                yield chat


def discover_group_chat_id(updates: Mapping[str, Any]) -> str | None:
    """Return one group or supergroup id. A forum wins when several chats appear."""
    groups: dict[str, bool] = {}
    for chat in _walk_chats(updates):
        if chat.get("type") not in {"group", "supergroup"}:
            continue
        groups[str(chat["id"])] = bool(chat.get("is_forum"))
    if not groups:
        return None
    forums = [chat_id for chat_id, is_forum in groups.items() if is_forum]
    if len(forums) == 1:
        return forums[0]
    if len(groups) == 1:
        return next(iter(groups))
    return None


def harvest_created_topics(updates: Mapping[str, Any]) -> dict[str, str]:
    """Collect topic titles already announced in a getUpdates payload."""
    found: dict[str, str] = {}
    for item in updates.get("result") or []:
        if not isinstance(item, dict):
            continue
        message = item.get("message") or {}
        if not isinstance(message, dict):
            continue
        created = message.get("forum_topic_created") or {}
        thread_id = message.get("message_thread_id")
        name = created.get("name") if isinstance(created, dict) else None
        if name and thread_id is not None:
            found[str(name)] = str(thread_id)
    return found


def _topic_title(name: str) -> str:
    lowered = name.strip().lower()
    if lowered in TOPIC_TITLES:
        return TOPIC_TITLES[lowered]
    for title in TOPIC_TITLES.values():
        if lowered == title.lower():
            return title
    return name.strip()


def sync_topic_ids(existing: Mapping[str, str], *, is_forum: bool) -> tuple[dict[str, str], tuple[str, ...]]:
    """Seed General as the built-in topic and list the agent topics still missing.

    Telegram creates the General tab itself (message_thread_id 1). Calling
    createForumTopic for that name would add a second General tab, so the
    missing list is only Developer, Research, Automation, and Media.
    """
    current: dict[str, str] = {}
    for name, thread_id in existing.items():
        if str(name).startswith("_"):
            continue
        current[_topic_title(str(name))] = str(thread_id)
    if not is_forum:
        return current, ()
    current.setdefault("General", GENERAL_THREAD_ID)
    return current, topics_to_create(set(current))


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
    return tuple(TOPIC_TITLES[name] for name in AGENTS if name != "general" and TOPIC_TITLES[name] not in existing_names)


def profile_routes(chat_id: str, topic_ids: Mapping[str, str], user_ids: tuple[str, ...]) -> list[dict[str, str]]:
    """Pin each agent topic, and private chats from allowed users, to a profile."""
    routes: list[dict[str, str]] = []
    for name in AGENTS:
        title = TOPIC_TITLES[name]
        thread_id = topic_ids.get(name) or topic_ids.get(title) or ""
        if name == "general" and not thread_id:
            thread_id = GENERAL_THREAD_ID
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


def create_missing_topics(
    current: Mapping[str, str],
    missing: tuple[str, ...],
    create,
) -> dict[str, str]:
    """Call create only for titles that are not already bound."""
    updated = {str(name): str(thread_id) for name, thread_id in current.items()}
    for name in missing:
        if name in updated:
            continue
        thread_id = str(create(name))
        if not thread_id.isdigit():
            raise TelegramPlanError(f"topic {name} returned an invalid thread id")
        updated[name] = thread_id
    return updated


TOPICS_BEGIN = "  # hermes-swarm-topics: begin"
TOPICS_END = "  # hermes-swarm-topics: end"


def render_routes_yaml(routes: list[dict[str, str]]) -> str:
    """Quote every scalar so numeric chat ids stay strings."""
    lines = [TOPICS_BEGIN, "  profile_routes:"]
    for route in routes:
        lines.append(f"    - name: {json.dumps(route['name'])}")
        lines.append(f"      platform: {json.dumps(route['platform'])}")
        lines.append(f"      profile: {json.dumps(route['profile'])}")
        lines.append(f"      chat_id: {json.dumps(route['chat_id'])}")
        thread_id = route.get("thread_id")
        if thread_id:
            lines.append(f"      thread_id: {json.dumps(thread_id)}")
    lines.append(TOPICS_END)
    return "\n".join(lines)


def install_routes(text: str, routes: list[dict[str, str]]) -> str:
    """Replace the managed route block, or the empty profile_routes list, once."""
    block = render_routes_yaml(routes)
    if TOPICS_BEGIN in text and TOPICS_END in text:
        pattern = re.compile(re.escape(TOPICS_BEGIN) + r".*?" + re.escape(TOPICS_END), re.DOTALL)
        return pattern.sub(lambda _match: block, text, count=1)
    needle = "  profile_routes: []"
    if needle not in text:
        raise TelegramPlanError("profile_routes block was not found")
    return text.replace(needle, block, 1)


def telegram_method(token: str, method: str, payload: dict | None = None, *, opener=urllib.request.urlopen) -> dict:
    """Call one Bot API method. Failures never include the request URL."""
    if not token or any(character.isspace() for character in token):
        raise TelegramPlanError("telegram token is missing")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with opener(request, timeout=30) as response:
            raw = response.read()
        body = json.loads(raw.decode())
    except TelegramPlanError:
        raise
    except Exception:
        raise TelegramPlanError(f"telegram {method} failed") from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        description = ""
        if isinstance(body, dict):
            description = str(body.get("description") or "")[:160]
        if token in description:
            description = "rejected"
        raise TelegramPlanError(f"telegram {method} rejected {description}".strip())
    return body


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
