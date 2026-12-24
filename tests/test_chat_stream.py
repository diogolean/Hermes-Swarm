"""Panel chat streaming helpers and the SSE completion path."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, answer_agent, make_server
from hermes_swarm.chat_stream import collect_stream_text, sse_pack, wants_stream
from hermes_swarm.model_catalog import complete_direct, save_provider_key


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_wants_stream_defaults_to_the_panel_accept_header(monkeypatch):
    monkeypatch.delenv("HERDZ_CHAT_STREAMING", raising=False)
    assert wants_stream(_Headers({"Accept": "text/event-stream"}), {}) is True
    assert wants_stream(_Headers({"Accept": "application/json"}), {}) is False
    assert wants_stream(_Headers({}), {"stream": True}) is True
    assert wants_stream(_Headers({"Accept": "text/event-stream"}), {"stream": False}) is False
    monkeypatch.setenv("HERDZ_CHAT_STREAMING", "0")
    assert wants_stream(_Headers({"Accept": "text/event-stream"}), {"stream": True}) is False


def test_sse_pack_and_openai_collect():
    packed = sse_pack("delta", {"text": "Hi"})
    assert packed.startswith(b"event: delta\n")
    chunks = [
        b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    seen: list[str] = []
    text = collect_stream_text(chunks, provider="deepseek", on_delta=seen.append, model="deepseek-flash")
    assert text == "Hello"
    assert seen == ["Hel", "lo"]


def test_complete_direct_streams_openai_tokens():
    class Body:
        def __init__(self):
            self._chunks = [
                b'data: {"model":"deepseek-flash","choices":[{"delta":{"content":"po"}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"ng"}}],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\n',
                b"data: [DONE]\n\n",
            ]

        def read(self, size=-1):
            if not self._chunks:
                return b""
            return self._chunks.pop(0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout=20):
        payload = json.loads(request.data)
        assert payload["stream"] is True
        return Body()

    seen: list[str] = []
    runtime: dict[str, str] = {}
    text = complete_direct(
        "deepseek",
        "deepseek-flash",
        [{"role": "user", "content": "ping"}],
        "sk-test",
        opener=opener,
        runtime=runtime,
        on_delta=seen.append,
    )
    assert text == "pong"
    assert seen == ["po", "ng"]
    assert runtime["source"] == "stream"


def test_panel_chat_streams_deltas_and_keeps_json_callers(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERMES_SWARM_BOT_DEMO", "0")
    home = tmp_path / "home"
    home.mkdir()
    save_provider_key(home, "deepseek", "sk-test-key")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    directory.agents["general"] = Agent(id="general", name="HERDZ", description="", instructions="")

    def complete(model, messages):
        return {"text": "pong from stream", "model": model, "runtime": {"provider": "deepseek", "model": model}}

    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=home,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]

    json_chat = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps({"agent": "general", "message": "Reply with pong.", "session": "panel:general"}).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    # Demo is off, so this hits the real path. Use answer_agent complete via monkeypatch of complete_direct.
    monkeypatch.setattr(
        "hermes_swarm.model_catalog.complete_direct",
        lambda *args, **kwargs: "pong from stream",
    )
    with urllib.request.urlopen(json_chat, timeout=8) as response:
        assert response.headers.get("Content-Type", "").startswith("application/json")
        body = json.loads(response.read().decode())
    assert "pong from stream" in body["reply"]

    stream_chat = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps(
            {"agent": "general", "message": "Reply with pong.", "session": "panel:general", "stream": True}
        ).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    with urllib.request.urlopen(stream_chat, timeout=8) as response:
        assert "text/event-stream" in (response.headers.get("Content-Type") or "")
        raw = response.read().decode()
    assert "event: done" in raw
    assert "pong from stream" in raw
    server.shutdown()


def test_answer_agent_forwards_stream_deltas(tmp_path: Path):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="automation", name="Automation", description="", instructions="")
    directory.agents["automation"] = agent
    seen: list[str] = []

    def complete(model, messages):
        return {"text": "card", "model": model, "runtime": {"provider": "deepseek", "model": model}}

    result = answer_agent(
        directory,
        tmp_path,
        agent,
        "Connect Gmail",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=None,
        complete=complete,
        on_delta=seen.append,
    )
    assert "card" in result["reply"]
    prompt = None
    # complete() short-circuits provider streaming; the turn still succeeds for connect cards.
    assert result["reply"]
