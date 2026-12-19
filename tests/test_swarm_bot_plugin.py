"""The gateway plugin loads its own DSML parser and skips other models."""

import importlib.util
import json
import logging
import sys
import types
from pathlib import Path

from hermes_swarm.dsml import plugin_dsml_path, preview_text, split_dsml

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "swarm-bot"
DSML_TEXT = (
    '<｜DSML｜calls><｜DSML｜invoke name="bash">'
    '<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>'
    "</｜DSML｜invoke></｜DSML｜calls>"
)


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_panel_uses_the_plugin_parser():
    path = plugin_dsml_path()
    assert path.resolve() == (PLUGIN / "dsml.py").resolve()
    assert "import hermes_swarm" not in path.read_text(encoding="utf-8")
    assert split_dsml.__code__.co_filename == str(path)
    assert "DSML" not in preview_text(DSML_TEXT)
    assert preview_text(DSML_TEXT) == "Tool call"
    assert preview_text("Checking the workspace.\n" + DSML_TEXT).startswith("Checking the workspace.")


def test_non_deepseek_response_is_not_rewritten():
    parser = _load(PLUGIN / "dsml.py", "swarm_bot_dsml_test")

    class ToolCall:
        def __init__(self, id, name, arguments, provider_data=None):
            self.id = id
            self.name = name
            self.arguments = arguments

    class Normalized:
        def __init__(self, content):
            self.content = content
            self.tool_calls = None
            self.finish_reason = "stop"

    class Transport:
        def normalize_response(self, response, **kwargs):
            del kwargs
            return Normalized(response.content)

    chat = types.ModuleType("agent.transports.chat_completions")
    chat.ChatCompletionsTransport = Transport
    types_mod = types.ModuleType("agent.transports.types")
    types_mod.ToolCall = ToolCall
    saved = {name: sys.modules.get(name) for name in ("agent", "agent.transports", "agent.transports.chat_completions", "agent.transports.types")}
    sys.modules["agent"] = types.ModuleType("agent")
    sys.modules["agent.transports"] = types.ModuleType("agent.transports")
    sys.modules["agent.transports.chat_completions"] = chat
    sys.modules["agent.transports.types"] = types_mod
    try:
        assert parser.install_transport_hook() is True

        class Response:
            def __init__(self, model, content):
                self.model = model
                self.content = content

        other = Transport().normalize_response(Response("gemini-2.5-flash", DSML_TEXT))
        assert "DSML" in other.content
        assert other.tool_calls is None
        recovered = Transport().normalize_response(Response("deepseek-flash", DSML_TEXT))
        assert recovered.finish_reason == "tool_calls"
        assert recovered.tool_calls[0].name == "bash"
        assert "DSML" not in (recovered.content or "")
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def test_missing_transport_warns_once(caplog):
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_test")
    plugin._dsml_warned = False
    saved = {name: sys.modules.get(name) for name in ("agent", "agent.transports", "agent.transports.chat_completions", "agent.transports.types")}
    for name in saved:
        sys.modules.pop(name, None)
    try:
        with caplog.at_level(logging.WARNING, logger="swarm_bot"):
            plugin._install_dsml()
            plugin._install_dsml()
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    warnings = [record.message for record in caplog.records if record.name == "swarm_bot"]
    assert len(warnings) == 1
    assert "DSML recovery did not install" in warnings[0]


def test_register_uses_the_023_plugin_api():
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_register")

    class Context:
        def __init__(self):
            self.hooks = []
            self.tools = []
            self.commands = []

        def register_hook(self, name, callback):
            self.hooks.append((name, callback))

        def register_tool(self, **kwargs):
            self.tools.append(kwargs)

        def register_command(self, name, handler, description=""):
            self.commands.append(name)

    ctx = Context()
    plugin.register(ctx)
    assert ctx.hooks[0][0] == "pre_llm_call"
    assert ctx.tools[0]["name"] == "request_connection"
    assert "parameters" in ctx.tools[0]["schema"]
    assert ctx.tools[0]["handler"]() .endswith("[[herdz-connect:gmail]]")
    assert ctx.tools[0]["handler"]("notion").endswith("[[herdz-connect:notion]]")
    assert "herdz-connect" not in ctx.tools[0]["handler"]("captain-first-mate")
    assert ctx.commands == ["v4", "flash", "novoagente", "swarm", "council"]
    assert "pre_tool_call" in [name for name, _callback in ctx.hooks]


def test_connected_gmail_is_not_a_nous_check(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_gmail_status")
    folder = tmp_path / "swarm-bot"
    folder.mkdir()
    (folder / "gmail-status.json").write_text(
        json.dumps({"state": "connected", "email": "diogolean@gmail.com", "tools": "ok"}),
        encoding="utf-8",
    )

    class Context:
        def __init__(self):
            self.hooks = []
            self.tools = []

        def register_hook(self, name, callback):
            self.hooks.append((name, callback))

        def register_tool(self, **kwargs):
            self.tools.append(kwargs)

        def register_command(self, name, handler, description=""):
            return None

    ctx = Context()
    plugin.register(ctx)
    answer = ctx.tools[0]["handler"]()
    assert "include this exact line" not in answer
    assert "Do NOT output [[herdz-connect:gmail]] unless the operator explicitly asks to switch account or reconnect." in answer
    assert "diogolean@gmail.com" in answer
    assert "mcp_gmail_" in answer
    hint = ctx.hooks[0][1]()
    assert "manage_connections" in hint["context"]
    assert "mcp_gmail_" in hint["context"]
    assert "diogolean@gmail.com" in hint["context"]
    assert "Do NOT output [[herdz-connect:gmail]] unless the operator explicitly asks to switch account or reconnect." in hint["context"]
    assert "mcp__gmail__gmail_read" in hint["context"]
    assert "connectors__gmail__FETCH_MESSAGE_BY_MESSAGE_ID" in hint["context"]
    assert "Nous Gmail is not connected" in hint["context"]
    assert "include exactly one line\n[[herdz-connect:gmail]]" not in hint["context"]


def test_swarm_command_handler_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERDZ_PROFILE_RUNNER", "skip")
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_swarm_cmd")
    handler = plugin._swarm_command(object())
    plain = handler("compare the notes", session_key="agent:automation:telegram:1")
    assert isinstance(plain, str) and plain.strip()
    assert "Swarm finished (done)" in plain
    assert "[[herdz-swarm:" in plain
    started = handler("@research compare the notes", session_id="sess-1", turn_id="turn-1")
    assert isinstance(started, str)
    assert "Swarm finished (done)" in started
    assert "[[herdz-swarm:" in started


def test_calling_agent_resolves_from_profile_home_and_env(tmp_path, monkeypatch):
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_calling_agent")
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_AGENT", raising=False)
    monkeypatch.delenv("HERMES_SWARM_AGENT", raising=False)
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    profile = tmp_path / "profiles" / "developer"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert plugin._calling_agent() == "developer"
    monkeypatch.setenv("HERMES_PROFILE", "media")
    assert plugin._calling_agent() == "media"
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert plugin._calling_agent() == "runpod-expert"
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
    assert 'agent = "runpod-expert"' not in source
    assert "agent = _calling_agent(candidates=_session_values(raw, kwargs))" in source


def test_runpod_handler_uses_session_profile_on_shared_gateway(monkeypatch):
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_session_agent")
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_AGENT", raising=False)
    monkeypatch.delenv("HERMES_SWARM_AGENT", raising=False)
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    monkeypatch.setenv("HERMES_HOME", "/opt/data")
    assert plugin._calling_agent("agent:search-atlas-priority:main") == "search-atlas-priority"
    assert plugin._calling_agent("agent:free:main") == "free"
    assert plugin._calling_agent("panel:developer") == "developer"
    assert plugin._calling_agent() == "runpod-expert"
    seen = {}

    def fake_status(home, agent, *, opener):
        del home, opener
        seen["agent"] = agent
        return {"status": "RUNNING", "gpu": "L40", "cost_per_hr": 0.4, "comfyui": True}

    monkeypatch.setattr("hermes_swarm.runpod_gen.pod_status", fake_status)
    reply = plugin._runpod_call("status", session_key="agent:search-atlas-priority:main")
    assert seen["agent"] == "search-atlas-priority"
    assert "runpod-expert" not in seen["agent"]
    assert "RUNNING" in reply
    reply = plugin._runpod_call("status", session_key="agent:free:main")
    assert seen["agent"] == "free"


def test_runpod_handler_reads_hermes_session_id(monkeypatch):
    plugin = _load(PLUGIN / "__init__.py", "swarm_bot_plugin_session_id")
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_AGENT", raising=False)
    monkeypatch.delenv("HERMES_SWARM_AGENT", raising=False)
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    monkeypatch.setenv("HERMES_HOME", "/opt/data")
    seen = {}

    def fake_status(home, agent, *, opener):
        del home, opener
        seen["agent"] = agent
        return {"status": "RUNNING", "gpu": "L40", "cost_per_hr": 0.4, "comfyui": True}

    monkeypatch.setattr("hermes_swarm.runpod_gen.pod_status", fake_status)
    for session_id, expected in (
        ("swarm-panel-search-atlas-priority", "search-atlas-priority"),
        ("swarm-panel-free", "free"),
        ("swarm-panel-search-atlas-priority-123", "search-atlas-priority"),
    ):
        reply = plugin._runpod_call("status", session_id=session_id)
        assert seen["agent"] == expected
        assert seen["agent"] != "runpod-expert"
        assert "RUNNING" in reply
    reply = plugin._runpod_call("status", context={"session_id": "swarm-panel-free"})
    assert seen["agent"] == "free"
    assert "RUNNING" in reply
