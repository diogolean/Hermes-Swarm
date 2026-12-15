"""Panel runs use an API session and do not hide gateway 4xx behind another provider."""

from __future__ import annotations

import io
import json
import sqlite3
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, BotUIError, answer_agent
from hermes_swarm.hermes_transcript import read_transcript, resolve_chat_target
from hermes_swarm.model_catalog import save_provider_key

DEEPSEEK_FLASH = "deepseek-flash"


class _Body:
    def __init__(self, payload: bytes, chunks: list[bytes] | None = None):
        self._payload = payload
        self._chunks = list(chunks or [])
        self.status = 200
        self.headers = {"Content-Type": "application/json"}

    def read(self, size: int = -1):
        if self._chunks:
            return self._chunks.pop(0)
        if size == -1 or size is None:
            body, self._payload = self._payload, b""
            return body
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _telegram_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "create table sessions (id text primary key, source text, thread_id text, profile_name text, message_count integer, last_activity_at real)"
    )
    connection.execute(
        "create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer)"
    )
    connection.execute(
        "insert into sessions (id, source, thread_id, profile_name, message_count, last_activity_at) values ('tg-automation', 'telegram', '7', 'automation', 2, 10)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('tg-automation', 'user', 'inbox from telegram', 1, 1)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('tg-automation', 'assistant', 'two unread', 2, 1)"
    )
    connection.commit()
    connection.close()


def test_telegram_owned_session_uses_the_api_session(tmp_path: Path):
    home = tmp_path
    _telegram_db(home / "profiles" / "automation" / "state.db")
    directory = AgentDirectory(home / "agents.json", home / "sessions.json", hermes_home=home)
    agent = Agent(id="automation", name="Automation", description="", instructions="", topic_id="7")
    directory.agents["automation"] = agent
    assert resolve_chat_target(home, agent) == ("automation", "tg-automation")
    seen: list[dict] = []

    def opener(request, timeout=30):
        del timeout
        if str(request.full_url).endswith("/events"):
            frames = [
                b'data: {"event":"run.completed","output":"Still two unread.","usage":{"input_tokens":2,"output_tokens":3}}\n\n',
            ]
            response = _Body(b"", frames)
            response.headers = {"Content-Type": "text/event-stream"}
            return response
        seen.append(json.loads(request.data.decode()))
        return _Body(json.dumps({"run_id": "run_panel_1", "status": "started"}).encode())

    result = answer_agent(
        directory,
        home,
        agent,
        "what is new",
        api_base="http://127.0.0.1:9",
        api_key="gw-key-1",
        opener=opener,
        session_key="panel:automation",
        principal_model=DEEPSEEK_FLASH,
        stream_sink=lambda _info: None,
    )
    assert seen[0]["session_id"] == "swarm-panel-automation"
    assert seen[0]["session_id"] != "tg-automation"
    history = json.dumps(seen[0]["conversation_history"])
    assert "inbox from telegram" in history
    assert "two unread" in history
    assert result["reply"]
    stored = read_transcript(home / "profiles" / "automation" / "state.db", "tg-automation")
    assert stored[0]["text"] == "inbox from telegram"
    assert stored[-1]["role"] == "assistant"


def test_runs_409_is_shown_without_another_provider(tmp_path: Path, capsys):
    save_provider_key(tmp_path, "gemini", "gemini-test-key")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="automation", name="Automation", description="", instructions="")
    directory.agents["automation"] = agent
    marker = "marker-99"
    urls: list[str] = []

    def opener(request, timeout=30):
        del timeout
        urls.append(request.full_url)
        if not str(request.full_url).endswith("/v1/runs"):
            raise AssertionError(request.full_url)
        raw = json.dumps({"error": {"code": "permission_denied", "message": f"denied for {marker}"}}).encode()
        raise urllib.error.HTTPError(request.full_url, 409, "Conflict", hdrs=None, fp=io.BytesIO(raw))

    calls: list[tuple[str, str]] = []

    def fake_direct(provider, model, *_args, **_kwargs):
        calls.append((provider, model))
        raise AssertionError(f"sent {model} to {provider}")

    with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
        with pytest.raises(BotUIError) as caught:
            answer_agent(
                directory,
                tmp_path,
                agent,
                "hello",
                api_base="http://127.0.0.1:9",
                api_key=marker,
                opener=opener,
                session_key="panel:automation",
                principal_model=DEEPSEEK_FLASH,
                stream_sink=lambda _info: None,
            )
    message = str(caught.value)
    assert "409" in message
    assert "permission_denied" in message
    assert marker not in message
    logged = capsys.readouterr().err
    assert "permission_denied" in logged
    assert marker not in logged
    assert calls == []
    assert urls == ["http://127.0.0.1:9/p/automation/v1/runs"]


def test_fallback_never_sends_a_model_a_provider_does_not_list(tmp_path: Path, monkeypatch):
    for name in (
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "TOGETHER_API_KEY",
        "DEEPINFRA_API_KEY",
        "OPENROUTER_API_KEY",
        "OPEN_ROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    save_provider_key(tmp_path, "gemini", "gemini-test-key")
    cache = tmp_path / "swarm-bot" / "model-list-cache.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps(
            {
                "providers": {
                    "gemini": {
                        "fetched_at": 1,
                        "models": [{"id": "gemini-2.5-flash", "provider": "gemini"}],
                        "error": "",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="automation", name="Automation", description="", instructions="")
    directory.agents["automation"] = agent
    calls: list[tuple[str, str]] = []

    def fake_direct(provider, model, *_args, **_kwargs):
        calls.append((provider, model))
        return "from direct"

    with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
        with pytest.raises(BotUIError):
            answer_agent(
                directory,
                tmp_path,
                agent,
                "hello",
                api_base="http://127.0.0.1:9",
                api_key="",
                opener=None,
                session_key="panel:automation",
                principal_model=DEEPSEEK_FLASH,
            )
    assert calls == []
    assert ("gemini", DEEPSEEK_FLASH) not in calls
