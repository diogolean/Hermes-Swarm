"""Telegram /v4, /flash, and /novoagente inside the Hermes gateway.

/v4 and /flash change only the current gateway session. The profile default
stays deepseek-flash. /novoagente is limited to the allowlisted user.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path("/opt/data/swarm-bot/src")
if ROOT.is_dir():
    sys.path.insert(0, str(ROOT))

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
HOME = Path("/opt/data")


def _allowed(user_id: str) -> bool:
    raw = os.environ.get("TELEGRAM_ALLOWED_USERS", "")
    allowed = {part.strip() for part in raw.split(",") if part.strip()}
    if not user_id:
        return bool(allowed)
    return user_id in allowed


def _user_id(raw_args: str, **kwargs) -> str:
    del raw_args
    source = kwargs.get("source")
    for candidate in (
        kwargs.get("user_id"),
        kwargs.get("sender_id"),
        getattr(source, "user_id", ""),
        getattr(source, "sender_id", ""),
    ):
        if candidate:
            return str(candidate)
    return ""


def _runner():
    import gc

    found = None
    for obj in gc.get_objects():
        cls = obj.__class__
        if cls.__name__ != "GatewayRunner" or cls.__module__ != "gateway.run":
            continue
        if found is not None:
            return None
        found = obj
    return found


def _apply_gateway(session_key: str, model: str) -> bool:
    from hermes_swarm.bot_agents import gateway_override

    runner = _runner()
    store = getattr(runner, "session_store", None)
    if runner is None or store is None or not hasattr(store, "set_model_override"):
        return False
    override = gateway_override(model)
    store.set_model_override(session_key, override)
    peek = getattr(runner, "_peek_session_state", None)
    state = peek(session_key) if callable(peek) else None
    conversation = getattr(state, "conversation", None)
    if conversation is not None:
        conversation.model_override = override
    evict = getattr(runner, "_evict_cached_agent", None)
    if callable(evict):
        evict(session_key)
    return True


def _directory():
    from hermes_swarm.bot_host import close_forum_topic, ensure_forum_topic, install_on_host, rewrite_config_routes

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_GROUP_ALLOWED_CHATS") or os.environ.get("TELEGRAM_CHAT_ID") or ""
    user_ids = tuple(part.strip() for part in os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",") if part.strip())

    def install(agent, files):
        install_on_host(
            agent,
            files,
            home=HOME,
            command=["hermes", "profile", "install", f"/opt/data/profiles/{agent.id}", "--name", agent.id, "-y"],
        )
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if key:
            from hermes_swarm.profile_provider import ensure_profile_provider

            ensure_profile_provider(HOME, agent.id, key)

    def ensure(agent):
        return ensure_forum_topic(agent, token=token, chat_id=chat_id)

    def close(agent):
        close_forum_topic(agent, token=token, chat_id=chat_id)

    def rewrite(routes):
        rewrite_config_routes(HOME / "config.yaml", routes)

    from hermes_swarm.bot_ui import AgentDirectory

    return AgentDirectory(
        HOME / "swarm-bot" / "agents.json",
        HOME / "swarm-bot" / "session-models.json",
        chat_id=chat_id,
        user_ids=user_ids,
        install_profile=install,
        ensure_topic=ensure,
        close_topic=close,
        rewrite_routes=rewrite,
    )


def _switch(model: str):
    def handler(raw_args: str = "", **kwargs):
        del raw_args
        key = str(kwargs.get("session_key") or "")
        if not key:
            return "Send this command inside a topic so only that topic changes."
        reply = _directory().command("/v4" if model == PRO else "/flash", key, True) or ""
        applied = _apply_gateway(key, model)
        status = "Gateway session updated." if applied else "Saved for this topic. The live gateway session was not updated."
        return f"{reply} {status}".strip()

    return handler


def _novoagente(raw_args: str = "", **kwargs):
    if not _allowed(_user_id(raw_args, **kwargs)):
        return "only the allowed user can create agents"
    text = raw_args.strip()
    line = text if text.startswith("/") else f"/novoagente {text}"
    try:
        return _directory().command(line, str(kwargs.get("session_key") or "telegram-create"), True) or ""
    except Exception as exc:
        message = str(exc)
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if token and token in message:
            message = "telegram request failed"
        return message[:200]


def _plugin_home() -> Path:
    raw = os.environ.get("HERMES_SWARM_HOME") or os.environ.get("HERMES_HOME") or ""
    return Path(raw) if raw else HOME


def _captao(raw_args: str = "", **kwargs):
    """Swallow /captao. HERDZ queues the text; this handler sends nothing.

    A None return is not delivered to Telegram, and busy_policy=dispatch keeps
    the line off the model even when a turn is already running. The spool is
    how HERDZ sees the command: a handled slash command returns before the
    gateway writes the agent transcript.
    """
    source = kwargs.get("source")
    record = {
        "user_id": _user_id(raw_args, **kwargs),
        "chat_id": str(getattr(source, "chat_id", "") or ""),
        "thread_id": str(getattr(source, "thread_id", "") or ""),
        "message_id": str(getattr(source, "message_id", "") or ""),
        "prompt": raw_args.strip(),
    }
    try:
        from hermes_swarm.captao import append_spool

        append_spool(_plugin_home(), record)
    except Exception:
        print("captao spool failed", file=sys.stderr)
    return None


def register(ctx) -> None:
    ctx.register_command("v4", handler=_switch(PRO), description="Use deepseek-v4-pro for this topic")
    ctx.register_command("flash", handler=_switch(FLASH), description="Use deepseek-flash for this topic")
    ctx.register_command("novoagente", handler=_novoagente, description="Create an agent: /novoagente Nome — description")
    try:
        ctx.register_command(
            "captao",
            handler=_captao,
            description="Send text to the PC captain",
            args_hint="<text>",
            busy_policy="dispatch",
        )
    except TypeError:
        ctx.register_command("captao", handler=_captao, description="Send text to the PC captain", args_hint="<text>")
