"""Telegram /v4, /flash, and /novoagente inside the Hermes gateway.

/v4 and /flash change only the current gateway session. The profile default
stays deepseek-flash. /novoagente is limited to the allowlisted user.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("swarm_bot")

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


def _load_swarm_plan():
    path = Path(__file__).resolve().parent / "swarm_plan.py"
    spec = importlib.util.spec_from_file_location("swarm_bot_plan", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "/opt/data"))


def _connect_hint(**kwargs):
    context = (
        "If the operator asks to connect or reconnect an account, include exactly one line "
        "[[herdz-connect:ID]] in the reply, where ID is the connection id (gmail for Gmail). "
        "Do that only when they asked to connect something. Do not invent an OAuth URL."
    )
    blob = str(kwargs.get("user_message") or kwargs.get("message") or "")
    messages = kwargs.get("messages") or []
    if isinstance(messages, list):
        for item in messages:
            if isinstance(item, dict):
                blob += "\n" + str(item.get("content") or "")
    if "/swarm" in blob.lower() or "swarm-playbook" in blob.lower():
        context += (
            " The operator started a swarm. Do not ask clarifying questions. "
            "Follow the swarm-playbook skill: one delegate_task call with tasks, a shared group, "
            "and an output_schema, at most 3 workers, then one verifier task, then you write the synthesis. "
            "Never assign captain-first-mate. Workers stay on deepseek-flash."
        )
    return {"context": context}


def _guard_assignee(tool_name="", args=None, **kwargs):
    del tool_name, kwargs
    try:
        plan = _load_swarm_plan()
    except Exception as exc:
        log.warning("swarm-bot assignee check did not load (%s): %s", type(exc).__name__, exc)
        return None
    if plan.assignee_blocked(args):
        return {"action": "block", "message": "captain-first-mate cannot be assigned swarm work"}
    return None


def _record_delegate(tool_name="", args=None, result=None, **kwargs):
    del kwargs
    if tool_name != "delegate_task":
        return None
    try:
        plan = _load_swarm_plan()
        home = _hermes_home()
        thinking = [item for item in plan.list_swarms(home) if item.get("status") == "thinking"]
        if not thinking:
            return None
        record = thinking[0]
        tasks = (args or {}).get("tasks") if isinstance(args, dict) else None
        group = ""
        if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict):
            group = str(tasks[0].get("group") or "")
        kind = "verifier" if group.endswith("-verify") else "workers"
        plan.apply_delegate_result(record, result, kind=kind)
        plan.save_swarm(home, record)
    except Exception as exc:
        log.warning("swarm-bot did not record delegate_task (%s): %s", type(exc).__name__, exc)
    return None


def _load_named(filename: str, module_name: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _provider_key(provider: str) -> str:
    names = {
        "deepseek": "DEEPSEEK_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "openai": "OPENAI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "deepinfra": "DEEPINFRA_API_KEY",
        "together": "TOGETHER_API_KEY",
    }
    value = os.environ.get(names.get(provider, ""), "").strip()
    if not value and provider == "openrouter":
        value = os.environ.get("OPEN_ROUTER_API_KEY", "").strip()
    return value


def _council_complete(provider: str, model: str, messages: list) -> dict:
    plan = _load_named("council.py", "swarm_bot_council_http")
    return plan.http_complete(provider, model, messages, _provider_key(provider))


def _council_command(raw_args: str = "", **kwargs):
    del kwargs
    plan = _load_named("council.py", "swarm_bot_council_cmd")
    try:
        prompt = plan.parse_council_prompt("/council " + str(raw_args or "").strip())
    except plan.CouncilError as exc:
        return str(exc)
    connected = {name for name in ("deepseek", "gemini", "openai", "openrouter", "deepinfra", "together") if _provider_key(name)}
    models = plan.usable_models(connected)
    members = plan.default_members(models)
    if not members:
        return "No connected models for a council."
    record = plan.run_council(prompt, members, plan.default_judge(models), _council_complete)
    plan.save_council(_hermes_home(), record)
    return f"Council finished.\n\n{plan.marker(record['id'])}"


def _swarm_command(ctx):
    def handler(raw_args: str = "", **kwargs):
        del kwargs
        plan = _load_swarm_plan()
        try:
            goal = plan.parse_swarm_goal("/swarm " + str(raw_args or "").strip())
        except plan.SwarmError as exc:
            return str(exc)
        parent = "general"
        home = _hermes_home()
        requested = os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()
        record = plan.new_swarm(parent, goal, plan.plan_from_decomposition(goal, parent, {}, verifier_model=requested))
        plan.reject_blocked(record)
        call = plan.fanout_call(record)
        dispatch = getattr(ctx, "dispatch_tool", None)
        if call.get("tasks") and callable(dispatch):
            try:
                plan.apply_delegate_result(record, dispatch("delegate_task", call), kind="workers")
                workers = record.get("workers") or []
                if workers and all(item.get("status") == "done" for item in workers):
                    summaries = [str(item.get("output") or "") for item in workers]
                    plan.apply_delegate_result(record, dispatch("delegate_task", plan.verifier_call(record, summaries)), kind="verifier")
            except Exception as exc:
                record["status"] = "error"
                for worker in record.get("workers") or []:
                    if worker.get("status") == "thinking":
                        worker["status"] = "error"
                        worker["log"] = f"delegate_task failed ({type(exc).__name__})"
        plan.save_swarm(home, record)
        count = len(record.get("workers") or [])
        return f"Swarm started. {count} workers, then a verifier, then the synthesis.\n\n{plan.marker(record['id'])}"

    return handler


def _request_connection(service: str = "gmail", **kwargs):
    import re

    raw = service
    if isinstance(raw, dict):
        nested = raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}
        raw = raw.get("service") or nested.get("service") or ""
    extra = kwargs.get("args") or kwargs.get("arguments") or {}
    if not raw and isinstance(extra, dict):
        raw = extra.get("service") or ""
    ident = str(raw or "gmail").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", ident):
        ident = "gmail"
    return (
        "Tell the operator you can connect it here, and include this exact line in your reply:\n"
        f"[[herdz-connect:{ident}]]"
    )


_dsml_warned = False
_tool_warned = False


def _load_bundled_dsml():
    """Load dsml.py beside this file. The gateway cannot import hermes_swarm."""
    path = Path(__file__).resolve().parent / "dsml.py"
    if not path.is_file():
        raise ImportError(f"swarm-bot DSML parser is missing at {path}")
    spec = importlib.util.spec_from_file_location("swarm_bot_dsml", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _warn_dsml(message: str) -> None:
    global _dsml_warned
    if _dsml_warned:
        return
    _dsml_warned = True
    log.warning("%s", message)


def _install_dsml() -> None:
    try:
        module = _load_bundled_dsml()
        installed = bool(module.install_transport_hook())
    except Exception as exc:
        _warn_dsml(f"swarm-bot DSML recovery did not load ({type(exc).__name__}): {exc}")
        return
    if not installed:
        _warn_dsml("swarm-bot DSML recovery did not install: Hermes chat completions transport was not found")


def _register_connection_tool(ctx) -> None:
    global _tool_warned
    register_tool = getattr(ctx, "register_tool", None)
    if not callable(register_tool):
        if not _tool_warned:
            _tool_warned = True
            log.warning("swarm-bot request_connection was not registered: this Hermes build has no register_tool")
        return
    schema = {
        "name": "request_connection",
        "description": "Show a HERDZ Connect card so the operator can connect an account. It is saved globally and enabled for this agent.",
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Connection id, for example gmail"},
            },
            "required": ["service"],
        },
    }
    try:
        register_tool(name="request_connection", toolset="herdz", schema=schema, handler=_request_connection)
    except Exception as exc:
        if not _tool_warned:
            _tool_warned = True
            log.warning("swarm-bot request_connection was not registered (%s): %s", type(exc).__name__, exc)


def register(ctx) -> None:
    _install_dsml()
    try:
        ctx.register_hook("pre_llm_call", _connect_hint)
    except Exception as exc:
        log.warning("swarm-bot pre_llm_call hook was not registered (%s): %s", type(exc).__name__, exc)
    try:
        ctx.register_hook("pre_tool_call", _guard_assignee)
    except Exception as exc:
        log.warning("swarm-bot pre_tool_call hook was not registered (%s): %s", type(exc).__name__, exc)
    try:
        ctx.register_hook("post_tool_call", _record_delegate)
    except Exception as exc:
        log.warning("swarm-bot post_tool_call hook was not registered (%s): %s", type(exc).__name__, exc)
    _register_connection_tool(ctx)
    ctx.register_command("v4", handler=_switch(PRO), description="Use deepseek-v4-pro for this topic")
    ctx.register_command("flash", handler=_switch(FLASH), description="Use deepseek-flash for this topic")
    ctx.register_command("novoagente", handler=_novoagente, description="Create an agent: /novoagente Nome — description")
    ctx.register_command("swarm", handler=_swarm_command(ctx), description="Fan out a goal: /swarm <goal>")
    ctx.register_command("council", handler=_council_command, description="Ask several models: /council <prompt>")
