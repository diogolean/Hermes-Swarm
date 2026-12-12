"""Canonical HERDZ ask path used by the panel, POST /api/ask, and the CLI.

Resolves the same thread the panel writes, optionally rebuilds capped context,
runs one chat turn, and records it idempotently. Transcript text is not logged.
"""

from __future__ import annotations

import re
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.hermes_transcript import (
    SKIP_PROFILES,
    composite_id,
    db_for_profile,
    find_idempotent_turn,
    resolve_chat_target,
)

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,160}$")


def perform_ask(
    directory,
    home: Path | None,
    agent: Agent,
    message: str,
    *,
    api_base: str,
    api_key: str,
    opener,
    model: str = "",
    idempotency_key: str = "",
    record: bool = True,
    include_history: bool = True,
    peer_chars: int = 8000,
    complete=None,
) -> dict:
    from hermes_swarm.bot_ui import BotUIError, answer_agent

    text = (message or "").strip()
    if agent.id in SKIP_PROFILES:
        raise BotUIError("agent is not available")
    if not text:
        raise BotUIError("message is required")
    if len(text) > 32000:
        raise BotUIError("message is too long")
    key = (idempotency_key or "").strip()
    if key and not _KEY_RE.fullmatch(key):
        raise BotUIError("invalid idempotency_key")
    if home is None:
        raise BotUIError("hermes home is not configured")
    profile, session_id = resolve_chat_target(home, agent)
    if profile in SKIP_PROFILES:
        raise BotUIError("agent is not available")
    platform_key = f"ask:{key}" if key else ""
    if platform_key and record:
        found = find_idempotent_turn(home, db_for_profile(home, profile), session_id, platform_key)
        if found:
            return {
                "ok": True,
                "duplicate": True,
                "reply": found["assistant"],
                "session": session_id,
                "profile": profile,
                "conversation": composite_id(profile, session_id),
                "message_id": found["message_id"],
                "model": model,
            }
    result = answer_agent(
        directory,
        home,
        agent,
        text,
        api_base=api_base,
        api_key=api_key,
        opener=opener,
        session_key=f"panel:{agent.id}",
        principal_model=model,
        complete=complete,
        include_history=include_history,
        peer_chars=max(0, min(int(peer_chars), 8000)),
        platform_message_id=platform_key if record else "",
        record=record,
    )
    reply = str(result.get("reply") or "")
    return {
        "ok": True,
        "duplicate": False,
        "reply": reply,
        "session": str(result.get("session") or session_id),
        "profile": profile,
        "conversation": composite_id(profile, str(result.get("session") or session_id)),
        "message_id": str(result.get("message_id") or ""),
        "model": str(result.get("model") or model),
        "served_model": str(result.get("served_model") or ""),
        "served_provider": str(result.get("served_provider") or ""),
    }
