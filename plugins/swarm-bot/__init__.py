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


def _profile_names(home: Path | None = None) -> list[str]:
    root = Path(home) if home is not None else _hermes_home()
    folder = root.parent if root.parent.name == "profiles" else root / "profiles"
    if not folder.is_dir():
        return []
    try:
        names = [path.name for path in folder.iterdir() if path.is_dir() and path.name]
    except OSError:
        return []
    return sorted(names, key=len, reverse=True)


def _match_profile(rest: str, names: list[str]) -> str:
    text = (rest or "").strip()
    if not text:
        return ""
    if names:
        for name in names:
            if text == name or text.startswith(name + "-"):
                return name
        return ""
    head, _sep, tail = text.rpartition("-")
    if head and tail.isdigit():
        return head
    return text


def _profile_from_session(session_key: str | None) -> str:
    """Read a profile from session_key, panel, swarm-panel, swarm, or a bare id."""
    text = str(session_key or "").strip()
    if not text:
        return ""
    parts = text.split(":")
    if len(parts) >= 2 and parts[0] in {"agent", "panel"}:
        name = parts[1].strip()
        if parts[0] == "agent" and name in {"main", "default", ""}:
            return "general"
        return name
    names = _profile_names()
    if text.startswith("swarm-panel-"):
        return _match_profile(text[len("swarm-panel-") :], names)
    if text.startswith("swarm-"):
        return _match_profile(text[len("swarm-") :], names)
    if ":" not in text and names and text in names:
        return text
    return ""


def _calling_agent(session_key: str | None = None, candidates: list[str] | None = None) -> str:
    """Calling profile from the session, then env, then HERMES_HOME."""
    values = []
    if session_key:
        values.append(str(session_key))
    for item in candidates or []:
        text = str(item or "").strip()
        if text and text not in values:
            values.append(text)
    for value in values:
        named = _profile_from_session(value)
        if named:
            return named
    for key in ("HERMES_PROFILE", "HERMES_AGENT", "HERMES_SWARM_AGENT", "HERMES_PROFILE_NAME"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    home = _hermes_home()
    if home.parent.name == "profiles" and home.name:
        return home.name
    return "runpod-expert"


def _session_values(raw, kwargs) -> list[str]:
    found: list[str] = []

    def take(source) -> None:
        if not isinstance(source, dict):
            return
        for field in ("session_key", "session_id", "conversation_id", "task_id"):
            value = str(source.get(field) or "").strip()
            if value and value not in found:
                found.append(value)
        context = source.get("context")
        if isinstance(context, dict):
            take(context)
        elif isinstance(context, str) and context.strip() and context.strip() not in found:
            found.append(context.strip())

    take(kwargs)
    take(raw if isinstance(raw, dict) else {})
    return found


def _session_key(raw, kwargs) -> str:
    values = _session_values(raw, kwargs)
    return values[0] if values else ""


def _gmail_public() -> dict:
    import json

    path = _hermes_home() / "swarm-bot" / "gmail-status.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _nous_gmail_connected() -> bool:
    import json

    path = _hermes_home() / "swarm-bot" / "nous-connectors.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    rows = data.get("apps") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return False
    for item in rows:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("id") or item.get("slug") or "").strip().lower()
        if ident == "gmail" and str(item.get("status") or "") == "connected":
            return True
    return False


def _gmail_status_line() -> str:
    status = _gmail_public()
    state = str(status.get("state") or "")
    email = str(status.get("email") or "").replace("\r", " ").replace("\n", " ").strip()
    if len(email) > 200:
        email = ""
    line = (
        " Gmail here is the HERDZ account `gmail` (tools mcp_gmail_*, including gmail_search). "
        "Do not use manage_connections or Nous connectors to check Gmail."
    )
    if state == "connected":
        who = f" ({email})" if email else ""
        line += (
            f" Gmail is connected{who}. State: connected. "
            "Do NOT output [[herdz-connect:gmail]] unless the operator explicitly asks to switch account or reconnect."
        )
        if not _nous_gmail_connected():
            line += (
                " Read mail with the HERDZ tools mcp__gmail__gmail_search, mcp__gmail__gmail_read, and mcp__gmail__gmail_count. "
                "Do not call Nous tools such as connectors__gmail__FETCH_MESSAGE_BY_MESSAGE_ID. Nous Gmail is not connected."
            )
    elif state == "reconnect":
        line += " State: reconnect."
    elif state:
        line += f" State: {state}."
    return line


def _connect_hint(**kwargs):
    gmail_connected = str(_gmail_public().get("state") or "") == "connected"
    if gmail_connected:
        lead = (
            "Do NOT output [[herdz-connect:gmail]] unless the operator explicitly asks to switch account or reconnect. "
            "If they ask to connect a different account, include exactly one line [[herdz-connect:ID]] for that account. "
            "Do not invent an OAuth URL."
        )
    else:
        lead = (
            "If the operator asks to connect or reconnect an account, include exactly one line "
            "[[herdz-connect:ID]] in the reply, where ID is gmail, a Nous app slug such as googledrive, or an MCP server such as notion. "
            "Do that only when they asked to connect something. Do not invent an OAuth URL."
        )
    context = lead + _gmail_status_line()
    blob = str(kwargs.get("user_message") or kwargs.get("message") or "")
    messages = kwargs.get("messages") or []
    if isinstance(messages, list):
        for item in messages:
            if isinstance(item, dict):
                blob += "\n" + str(item.get("content") or "")
    if "/swarm" in blob.lower() or "swarm-playbook" in blob.lower():
        try:
            plan = _load_swarm_plan()
            plan.mark_swarm_turn(
                _hermes_home(),
                str(kwargs.get("session_id") or ""),
                str(kwargs.get("turn_id") or ""),
            )
        except Exception as exc:
            log.warning("swarm-bot did not mark the swarm turn (%s): %s", type(exc).__name__, exc)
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
    if tool_name != "delegate_task":
        return None
    try:
        plan = _load_swarm_plan()
        home = _hermes_home()
        record = plan.swarm_for_turn(
            home,
            str(kwargs.get("session_id") or ""),
            str(kwargs.get("turn_id") or ""),
        )
        if record is None:
            return None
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
    selection = _load_named("selection.py", "swarm_bot_selection_council")
    try:
        parsed = selection.parse_command("/council " + str(raw_args or "").strip(), "council")
    except selection.SelectionError as exc:
        return str(exc)
    if parsed is None:
        return "Usage: /council <prompt>"
    home = _hermes_home()
    members = list(parsed["picks"])
    if not members:
        remembered = selection.load_last(home, "council")
        if isinstance(remembered, dict) and isinstance(remembered.get("picks"), list):
            members = remembered["picks"]
    if not members:
        return "Add members, for example /council @research model:deepseek-flash <prompt>"
    judge = {"provider": "deepseek", "id": "deepseek-flash", "label": "DeepSeek V4 Flash"}
    if isinstance(selection.load_last(home, "council").get("tail"), dict):
        judge = selection.load_last(home, "council")["tail"] or judge
    record = plan.run_council(str(parsed["prompt"]), members, judge, _council_complete)
    plan.save_council(_hermes_home(), record)
    return f"Council finished.\n\n{plan.marker(record['id'])}"


def _command_profile(kwargs: dict, allowed: tuple[str, ...]) -> str:
    """Profile for a plain /swarm. Session keys look like agent:<profile>:..."""
    session_key = str(kwargs.get("session_key") or "")
    parts = session_key.split(":")
    if len(parts) >= 2 and parts[0] == "agent":
        name = "general" if parts[1] in {"main", "default", ""} else parts[1]
        if name in allowed:
            return name
    for key in ("profile", "profile_name"):
        name = str(kwargs.get(key) or "").strip().lower()
        if name in allowed:
            return name
    if "general" in allowed:
        return "general"
    return allowed[0]


def _swarm_command(ctx):
    def handler(raw_args: str = "", **kwargs):
        plan = _load_swarm_plan()
        selection = _load_named("selection.py", "swarm_bot_selection_cmd")
        try:
            parsed = selection.parse_command("/swarm " + str(raw_args or "").strip(), "swarm")
        except selection.SelectionError as exc:
            return str(exc)
        if parsed is None:
            return "Usage: /swarm <goal>"
        home = _hermes_home()
        goal = str(parsed.get("prompt") or "").strip()
        if not goal:
            return "Usage: /swarm <goal>"
        try:
            allowed = selection.allowlist(home)
            raw_picks = list(parsed.get("picks") or [])
            if not raw_picks:
                profile = _command_profile(kwargs, allowed)
                raw_picks = [{"kind": "agent", "id": profile, "label": profile}]
                goal_for_worker = plan.swarm_turn_text(goal)
            else:
                goal_for_worker = goal
            picks = [selection.normalize_pick(item, allowed) for item in raw_picks]
        except selection.SelectionError as exc:
            return str(exc)
        workers = []
        for index, item in enumerate(picks, start=1):
            workers.append(
                {
                    "id": f"w{index}",
                    "kind": item["kind"],
                    "title": item.get("label") or item["id"],
                    "profile": item["id"] if item["kind"] == "agent" else "",
                    "model": item["id"],
                    "provider": item.get("provider") or "",
                    "tools": item["kind"] == "agent",
                    "status": "queued",
                    "log": "Queued.",
                    "output": "",
                    "goal": goal_for_worker,
                    "context": "",
                    "tokens": None,
                    "cost": "",
                }
            )
        record = plan.new_swarm("general", goal, plan.plan_from_decomposition(goal, "general", {"workers": []}))
        record["session_id"] = str(kwargs.get("session_id") or "")
        record["turn_id"] = str(kwargs.get("turn_id") or "")
        record["workers"] = workers
        plan.mark_swarm_turn(home, record["session_id"], record["turn_id"], record["id"])
        caps = selection.limits(home)

        def model_call(row: dict) -> dict:
            return _council_complete(str(row.get("provider") or ""), str(row.get("model") or ""), [{"role": "user", "content": goal_for_worker}])

        def agent_call(row: dict) -> dict:
            return selection.run_profile(str(row.get("profile") or ""), goal_for_worker, allowed=allowed)

        selection.run_queued(
            workers,
            model_call=model_call,
            agent_call=agent_call,
            parallel=caps["parallel"],
            kanban_processes=caps["kanban_processes"],
        )
        plan.finish_workers(record, workers)
        plan.save_swarm(home, record)
        return f"Swarm finished ({record['status']}). {len(workers)} selected. Profile runs use hermes -p. Bare models have no tools.\n\n{plan.marker(record['id'])}"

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
    if ident == "captain-first-mate":
        return "That profile is not available."
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", ident):
        ident = "gmail"
    if ident in {"gmail", "status"}:
        status = _gmail_public()
        if str(status.get("state") or "") == "connected":
            email = str(status.get("email") or "").replace("\r", " ").replace("\n", " ").strip()
            who = f" ({email})" if email and len(email) <= 200 else ""
            return (
                f"Gmail is connected{who}. State: connected. Use the mcp_gmail_* tools. "
                "Do NOT output [[herdz-connect:gmail]] unless the operator explicitly asks to switch account or reconnect."
            )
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
                "service": {"type": "string", "description": "gmail, a Nous app slug such as googledrive, or an MCP server id such as notion"},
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


def _civitai_thread(kwargs: dict) -> str:
    for name in ("message_thread_id", "thread_id"):
        value = str(kwargs.get(name) or "")
        if value.isdigit():
            return value
    session = str(kwargs.get("session_key") or "")
    parts = [part for part in session.replace(":", "/").split("/") if part.isdigit()]
    return parts[-1] if parts else ""


def _civitai_generate(prompt: str = "", **kwargs):
    import urllib.request

    from hermes_swarm.civitai_gen import GRETA_LORA_AIR, CivitaiError, generate, send_photos

    fields: dict = {}
    if isinstance(prompt, dict):
        fields.update(prompt)
        nested = prompt.get("arguments") if isinstance(prompt.get("arguments"), dict) else {}
        fields.update(nested)
    extra = kwargs.get("args") or kwargs.get("arguments") or {}
    if isinstance(extra, dict):
        fields.update(extra)
    text = str(fields.get("prompt") or ("" if isinstance(prompt, dict) else prompt) or "").strip()

    def number(name: str, default, cast):
        raw = fields.get(name)
        if raw in (None, ""):
            return default
        try:
            return cast(raw)
        except (TypeError, ValueError):
            return default

    seed = fields.get("seed")
    try:
        parsed_seed = None if seed in (None, "") else int(seed)
    except (TypeError, ValueError):
        parsed_seed = None
    lora = fields["lora"] if "lora" in fields else GRETA_LORA_AIR

    def flag(name: str) -> bool:
        raw = fields.get(name)
        return raw is True or str(raw or "").strip().lower() in {"1", "true", "yes"}

    try:
        result = generate(
            _hermes_home(),
            text,
            opener=urllib.request.urlopen,
            negative_prompt=str(fields.get("negative_prompt") or ""),
            width=number("width", None, int),
            height=number("height", None, int),
            steps=number("steps", None, int),
            cfg=number("cfg", None, float),
            seed=parsed_seed,
            quantity=number("quantity", 1, int),
            model=str(fields.get("model") or ""),
            lora=str(lora or ""),
            lora_strength=number("lora_strength", 1.0, float),
            trigger_word=str(fields.get("trigger_word") or ""),
            preview=flag("preview"),
            allow_mature=flag("allow_mature") or flag("nsfw"),
        )
    except CivitaiError as exc:
        return str(exc)
    except Exception:
        return "Civitai image job failed."
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_GROUP_ALLOWED_CHATS") or os.environ.get("TELEGRAM_CHAT_ID") or ""
    thread = _civitai_thread(kwargs)
    if token and chat and thread and result.get("paths"):
        try:
            send_photos(token, chat, thread, result["paths"], opener=urllib.request.urlopen)
        except Exception:
            pass
    return result.get("text") or "Civitai image job failed."


def _civitai_batch(prompts=None, **kwargs):
    import threading
    import urllib.request
    import uuid

    from hermes_swarm.civitai_gen import CivitaiError, run_batch

    fields: dict = {}
    if isinstance(prompts, dict):
        fields.update(prompts)
    extra = kwargs.get("args") or kwargs.get("arguments") or {}
    if isinstance(extra, dict):
        fields.update(extra)
    raw = fields.get("prompts") if "prompts" in fields else prompts
    if isinstance(raw, str):
        try:
            import json

            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [line.strip() for line in raw.splitlines() if line.strip()]
    rows = []
    if isinstance(raw, list):
        for item in raw:
            text = str(item.get("prompt") if isinstance(item, dict) else item).strip()
            if text:
                rows.append(text)
    try:
        cap = float(fields.get("buzz_cap") if fields.get("buzz_cap") not in (None, "") else 0)
    except (TypeError, ValueError):
        cap = 0
    if not rows or cap <= 0:
        return "A batch needs prompts and a Buzz cap."
    ident = uuid.uuid4().hex[:12]
    home = _hermes_home()

    def work() -> None:
        try:
            run_batch(home, rows, opener=urllib.request.urlopen, agent="civitai-expert", buzz_cap=cap, batch_id=ident)
        except CivitaiError:
            return

    threading.Thread(target=work, daemon=True).start()
    return f"Batch {ident} started. {len(rows)} prompts, Buzz cap {cap}.\n[[herdz-batch:{ident}]]"


def _civitai_zip(agent: str = "", **kwargs):
    from hermes_swarm.media_library import MediaError, zip_marker

    fields: dict = {}
    if isinstance(agent, dict):
        fields.update(agent)
    extra = kwargs.get("args") or kwargs.get("arguments") or {}
    if isinstance(extra, dict):
        fields.update(extra)
    try:
        marker = zip_marker(
            agent=str(fields.get("agent") or ("" if isinstance(agent, dict) else agent) or "civitai-expert"),
            day=str(fields.get("date") or fields.get("day") or ""),
            batch=str(fields.get("batch") or ""),
        )
    except MediaError as exc:
        return str(exc)
    return f"Download the images.\n{marker}"


def _register_civitai_tool(ctx) -> None:
    register_tool = getattr(ctx, "register_tool", None)
    if not callable(register_tool):
        return
    schema = {
        "name": "civitai_generate",
        "description": "Generate a Civitai image. Saves the file and returns its path.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "negative_prompt": {"type": "string"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "steps": {"type": "integer"},
                "cfg": {"type": "number"},
                "seed": {"type": "integer"},
                "quantity": {"type": "integer"},
                "lora": {"type": "string"},
                "lora_strength": {"type": "number"},
                "trigger_word": {"type": "string"},
                "model": {"type": "string", "description": "Z-Image base or turbo. A flux AIR urn selects the optional FLUX path."},
                "preview": {"type": "boolean", "description": "Return a Buzz estimate and do not run the job."},
                "allow_mature": {"type": "boolean", "description": "Set allowMatureContent. Default false."},
            },
            "required": ["prompt"],
        },
    }
    from hermes_swarm.civitai_gen import BATCH_PROMPT_GUIDE

    batch_schema = {
        "name": "civitai_batch",
        "description": BATCH_PROMPT_GUIDE + " Stops at the Buzz cap.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompts": {"type": "array", "items": {"type": "string"}},
                "buzz_cap": {"type": "number", "description": "Hard Buzz cap for the whole batch."},
            },
            "required": ["prompts", "buzz_cap"],
        },
    }
    zip_schema = {
        "name": "civitai_zip",
        "description": "Return a download card for generated images. Use it when the operator asks to download everything or zip today's images.",
        "parameters": {
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "batch": {"type": "string"},
            },
        },
    }
    try:
        register_tool(name="civitai_generate", toolset="civitai", schema=schema, handler=_civitai_generate)
        register_tool(name="civitai_batch", toolset="civitai", schema=batch_schema, handler=_civitai_batch)
        register_tool(name="civitai_zip", toolset="civitai", schema=zip_schema, handler=_civitai_zip)
    except Exception as exc:
        log.warning("civitai tools were not registered (%s)", type(exc).__name__)


def _runpod_fields(raw, kwargs) -> dict:
    fields: dict = {}
    if isinstance(raw, dict):
        fields.update(raw)
    extra = kwargs.get("args") or kwargs.get("arguments") or {}
    if isinstance(extra, dict):
        fields.update(extra)
    return fields


def _runpod_call(action: str, raw=None, **kwargs):
    import urllib.request

    from hermes_swarm.runpod_gen import RunPodError, generate_images, generate_video, pod_status, ssh_exec, start_pod, stop_pod

    fields = _runpod_fields(raw, kwargs)
    home = _hermes_home()
    agent = _calling_agent(candidates=_session_values(raw, kwargs))
    if home.parent.name == "profiles":
        home = home.parent.parent
    try:
        if action == "status":
            data = pod_status(home, agent, opener=urllib.request.urlopen)
            return (
                f"Pod {data.get('status') or 'unknown'}. GPU {data.get('gpu') or 'unknown'}. "
                f"Cost {data.get('cost_per_hr') or 'unknown'} per hour. "
                f"ComfyUI {'reachable' if data.get('comfyui') else 'not reachable'}."
            )
        if action == "start":
            confirm = fields.get("confirm") is True or str(fields.get("confirm") or "").lower() in {"1", "true", "yes"}
            data = start_pod(home, agent, opener=urllib.request.urlopen, confirm=confirm)
            return f"Pod started. Cost {data.get('cost_per_hr') or 'unknown'} per hour. ComfyUI {'ready' if data.get('ready') else 'not ready'}."
        if action == "stop":
            stop_pod(home, agent, opener=urllib.request.urlopen)
            return "Pod stopped."
        if action == "ssh":
            return ssh_exec(home, agent, str(fields.get("command") or ""))
        if action == "image":
            prompts = fields.get("prompts") if isinstance(fields.get("prompts"), list) else [fields.get("prompt") or ""]
            result = generate_images(home, agent, [str(item) for item in prompts], opener=urllib.request.urlopen, lora_name=str(fields.get("lora") or "greta"))
            return result.get("text") or "RunPod image job failed."
        if action == "video":
            result = generate_video(
                home,
                agent,
                str(fields.get("image") or ""),
                str(fields.get("prompt") or ""),
                opener=urllib.request.urlopen,
            )
            return result.get("text") or "RunPod video job failed."
    except RunPodError as exc:
        return str(exc)
    except Exception:
        return "RunPod request failed."
    return "RunPod request failed."


def _register_runpod_tool(ctx) -> None:
    register_tool = getattr(ctx, "register_tool", None)
    if not callable(register_tool):
        return
    tools = (
        ("runpod_status", "Read the RunPod pod status, GPU, cost per hour, and ComfyUI reachability.", {}),
        ("runpod_start", "Start the RunPod pod after confirmation. Reports cost per hour.", {"confirm": {"type": "boolean"}}),
        ("runpod_stop", "Stop the RunPod pod.", {}),
        ("runpod_ssh_exec", "Run a command on the granted pod.", {"command": {"type": "string"}}),
        ("runpod_generate_image", "Generate images on the pod.", {"prompt": {"type": "string"}, "prompts": {"type": "array"}, "lora": {"type": "string"}}),
        ("runpod_generate_video", "Generate a video from an image.", {"image": {"type": "string"}, "prompt": {"type": "string"}}),
    )
    actions = {
        "runpod_status": "status",
        "runpod_start": "start",
        "runpod_stop": "stop",
        "runpod_ssh_exec": "ssh",
        "runpod_generate_image": "image",
        "runpod_generate_video": "video",
    }
    try:
        for name, description, properties in tools:
            action = actions[name]
            register_tool(
                name=name,
                toolset="runpod",
                schema={"name": name, "description": description, "parameters": {"type": "object", "properties": properties}},
                handler=lambda raw=None, _action=action, **kwargs: _runpod_call(_action, raw, **kwargs),
            )
    except Exception as exc:
        log.warning("runpod tools were not registered (%s)", type(exc).__name__)


def _panel_bases() -> list[str]:
    found = []
    configured = os.environ.get("HERDZ_PANEL_URL", "").strip().rstrip("/")
    for item in (configured, "http://127.0.0.1:9120", "http://host.docker.internal:9120"):
        if item and item not in found:
            found.append(item)
    return found


def _panel_token() -> str:
    token = os.environ.get("HERDZ_ASK_TOKEN", "").strip()
    if token:
        return token
    path = _hermes_home() / "secrets" / "herdz-ask-token"
    try:
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except OSError:
        return ""


def _panel_captain(method: str, path: str, payload: dict | None = None) -> dict | None:
    import json
    import urllib.error
    import urllib.request

    token = _panel_token()
    body = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for base in _panel_bases():
        request = urllib.request.Request(base + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                raw = response.read().decode("utf-8") or "{}"
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"result": data}
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            continue
    return None


def _captain_local():
    from hermes_swarm import captain

    return captain


def _docker_available() -> bool:
    from shutil import which

    return bool(which("docker"))


def _captain_tool(action: str, raw=None, **kwargs):
    fields = _runpod_fields(raw, kwargs)
    name = str(fields.get("name") or "").strip()
    try:
        if action == "list":
            data = _panel_captain("GET", "/api/captain/lanes")
            if data is None and _docker_available():
                data = _captain_local().captain_status()
            if data is None:
                return "Captain panel is unavailable."
            if not data.get("container_running"):
                return "Sandbox offline."
            lanes = data.get("lanes") or []
            if not lanes:
                return "No lanes."
            return "\n".join(f"{row.get('name')} · {row.get('status')}" for row in lanes if isinstance(row, dict))
        if action == "start":
            payload = {
                "name": name,
                "prompt": str(fields.get("prompt") or ""),
                "project": str(fields.get("project") or ""),
                "agent": _calling_agent(candidates=_session_values(raw, kwargs)),
            }
            data = _panel_captain("POST", "/api/captain/lanes", payload)
            if data is None and _docker_available():
                data = _captain_local().create_lane(payload["name"], payload["project"] or None, payload["prompt"] or None, payload["agent"])
            if data is None:
                return "Captain panel is unavailable."
            if data.get("error"):
                return str(data.get("error"))
            return f"Lane {data.get('name') or name} started."
        if action == "read":
            lines = int(fields.get("lines") or 80)
            data = _panel_captain("GET", f"/api/captain/lanes/{name}/output?lines={lines}")
            if data is None and _docker_available():
                data = _captain_local().read_lane(name, lines)
            if data is None:
                return "Captain panel is unavailable."
            return str(data.get("output") or data.get("error") or "")
        if action == "input":
            enter = fields.get("enter")
            payload = {"text": str(fields.get("text") or ""), "enter": True if enter is None else bool(enter)}
            data = _panel_captain("POST", f"/api/captain/lanes/{name}/input", payload)
            if data is None and _docker_available():
                data = _captain_local().send_input(name, payload["text"], payload["enter"])
            if data is None:
                return "Captain panel is unavailable."
            return "Sent." if data.get("ok") else str(data.get("error") or "Send failed.")
        if action == "stop":
            data = _panel_captain("DELETE", f"/api/captain/lanes/{name}")
            if data is None and _docker_available():
                data = _captain_local().stop_lane(name)
            if data is None:
                return "Captain panel is unavailable."
            return f"Lane {name} stopped."
    except Exception as exc:
        return str(exc) or "Captain request failed."
    return "Captain request failed."


def _register_captain_tool(ctx) -> None:
    register_tool = getattr(ctx, "register_tool", None)
    if not callable(register_tool):
        return
    tools = (
        ("captain_list_lanes", "List Captain lanes in the sandbox.", {}, "list"),
        ("captain_start_task", "Start a Captain lane and optional task.", {"name": {"type": "string"}, "prompt": {"type": "string"}, "project": {"type": "string"}}, "start"),
        ("captain_read_lane", "Read live output from a Captain lane.", {"name": {"type": "string"}, "lines": {"type": "integer"}}, "read"),
        ("captain_send_input", "Send input to a Captain lane.", {"name": {"type": "string"}, "text": {"type": "string"}, "enter": {"type": "boolean"}}, "input"),
        ("captain_stop_lane", "Stop a Captain lane.", {"name": {"type": "string"}}, "stop"),
    )
    try:
        for name, description, properties, action in tools:
            register_tool(
                name=name,
                toolset="captain",
                schema={"name": name, "description": description, "parameters": {"type": "object", "properties": properties}},
                handler=lambda raw=None, _action=action, **kwargs: _captain_tool(_action, raw, **kwargs),
            )
    except Exception as exc:
        log.warning("captain tools were not registered (%s)", type(exc).__name__)


def _supermemory_tool(action: str, raw=None, **kwargs):
    fields = _runpod_fields(raw, kwargs)
    home = _hermes_home()
    if home.parent.name == "profiles":
        home = home.parent.parent
    agent = _calling_agent(candidates=_session_values(raw, kwargs))
    try:
        from hermes_swarm.supermemory_client import supermemory_add, supermemory_search
    except ImportError:
        return "Supermemory is not connected. Add a Supermemory API key in APIs & SSH."
    if action == "search":
        data = supermemory_search(home, agent, str(fields.get("query") or ""), int(fields.get("limit") or 5))
        if not data.get("ok"):
            return str(data.get("error") or "Supermemory search failed.")
        rows = data.get("results") or []
        if not rows:
            return "No memories found."
        return "\n".join(str(row.get("content") or "") for row in rows if isinstance(row, dict))
    data = supermemory_add(home, agent, str(fields.get("content") or ""))
    if not data.get("ok"):
        return str(data.get("error") or "Supermemory save failed.")
    return "Saved to Supermemory."


def _register_supermemory_tool(ctx) -> None:
    register_tool = getattr(ctx, "register_tool", None)
    if not callable(register_tool):
        return
    tools = (
        ("supermemory_search", "Search Supermemory for this agent.", {"query": {"type": "string"}, "limit": {"type": "integer"}}, "search"),
        ("supermemory_add", "Save a note to Supermemory for this agent.", {"content": {"type": "string"}}, "add"),
    )
    try:
        for name, description, properties, action in tools:
            register_tool(
                name=name,
                toolset="supermemory",
                schema={"name": name, "description": description, "parameters": {"type": "object", "properties": properties}},
                handler=lambda raw=None, _action=action, **kwargs: _supermemory_tool(_action, raw, **kwargs),
            )
    except Exception as exc:
        log.warning("supermemory tools were not registered (%s)", type(exc).__name__)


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
    _register_civitai_tool(ctx)
    _register_runpod_tool(ctx)
    _register_captain_tool(ctx)
    _register_supermemory_tool(ctx)
    ctx.register_command("v4", handler=_switch(PRO), description="Use deepseek-v4-pro for this topic")
    ctx.register_command("flash", handler=_switch(FLASH), description="Use deepseek-flash for this topic")
    ctx.register_command("novoagente", handler=_novoagente, description="Create an agent: /novoagente Nome — description")
    ctx.register_command("swarm", handler=_swarm_command(ctx), description="Fan out a goal: /swarm <goal>")
    ctx.register_command("council", handler=_council_command, description="Ask several models: /council <prompt>")
