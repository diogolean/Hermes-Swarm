"""Panel profile chat goes through the gateway agent, not a bare provider call."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from unittest import mock

from hermes_swarm.agent_models import save_agent_models
from hermes_swarm.bot_agents import Agent, set_session_model
from hermes_swarm.bot_ui import AgentDirectory, answer_agent, completion_request, gateway_reply
from hermes_swarm.model_catalog import HYDROGEN_MODEL, save_provider_key

DEEPSEEK_FLASH = "deepseek-flash"


def test_answer_agent_prefers_session_principal_over_saved_default(tmp_path: Path):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="ui-reverse", name="UI Reverse", description="", instructions="")
    directory.agents["ui-reverse"] = agent
    save_agent_models(tmp_path, "ui-reverse", principal=DEEPSEEK_FLASH, qa="deepseek-v4-pro", qa_enabled=False, qa_rounds=1)
    set_session_model(directory.sessions, "panel:ui-reverse", HYDROGEN_MODEL)

    calls: list[str] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        calls.append(model)
        return {
            "text": "ok",
            "tokens": {"prompt": 1, "completion": 1},
            "model": model,
            "runtime": {"provider": "gemini", "model": model},
        }

    with mock.patch("hermes_swarm.skills.requested_skills_context", return_value=""):
        result = answer_agent(
        directory,
        tmp_path,
        agent,
        "hello",
        api_base="http://127.0.0.1:9",
        api_key="gw",
        opener=None,
        session_key="panel:ui-reverse",
        principal_model=HYDROGEN_MODEL,
        complete=complete,
        )
    assert result["model"] == HYDROGEN_MODEL
    assert calls == [HYDROGEN_MODEL]


def test_profile_chat_uses_the_gateway_even_when_a_deepseek_key_exists(tmp_path: Path):
    save_provider_key(tmp_path, "deepseek", "sk-test-key")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="automation", name="Automation", description="", instructions="")
    directory.agents["automation"] = agent
    dsml = (
        "<｜DSML｜tool_calls>\n"
        "<｜DSML｜invoke name=\"bash\">\n"
        "<｜DSML｜parameter name=\"command\" string=\"true\">gws auth status</｜DSML｜parameter>\n"
        "</｜DSML｜invoke>\n"
        "</｜DSML｜tool_calls>"
    )
    (tmp_path / "profiles" / "automation").mkdir(parents=True)
    db = tmp_path / "profiles" / "automation" / "state.db"
    import sqlite3

    with sqlite3.connect(db) as connection:
        connection.execute("create table sessions (id text primary key, source text)")
        connection.execute(
            "create table messages (id integer primary key, session_id text, role text, content text, active integer)"
        )
        connection.execute("insert into sessions (id, source) values ('swarm-automation', 'panel')")
        connection.execute(
            "insert into messages (session_id, role, content, active) values ('swarm-automation', 'assistant', ?, 1)",
            (dsml,),
        )
    seen: dict[str, object] = {}

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout=180):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data.decode())
        body = json.dumps(
            {
                "model": DEEPSEEK_FLASH,
                "runtime": {"provider": "deepseek", "model": DEEPSEEK_FLASH},
                "choices": [{"message": {"content": "Connect it here.\n[[herdz-connect:gmail]]"}}],
            }
        ).encode()
        return Response(body)

    def fake_direct(*args, **kwargs):
        raise AssertionError("profile chat must not call the provider directly")

    with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
        result = answer_agent(
            directory,
            tmp_path,
            agent,
            "conecta com meu gmail",
            api_base="http://127.0.0.1:9",
            api_key="gw-key",
            opener=opener,
            session_key="panel:automation",
            principal_model=DEEPSEEK_FLASH,
        )
    assert seen["url"] == "http://127.0.0.1:9/p/automation/v1/chat/completions"
    body = seen["body"]
    assert body["model"] == DEEPSEEK_FLASH
    assert body["provider"] == "deepseek"
    prior = body["messages"][:-1]
    assert prior
    assert "DSML" not in json.dumps(prior)
    assert "tool call" in json.dumps(prior).lower()
    assert "[[herdz-connect:gmail]]" in result["reply"]
    assert result["model"] == DEEPSEEK_FLASH


def test_dsml_only_gateway_reply_is_not_empty(tmp_path: Path):
    save_provider_key(tmp_path, "deepseek", "sk-test-key")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="general", name="Cadu", description="", instructions="")
    directory.agents["general"] = agent
    dsml = "<｜DSML｜tool_calls><｜DSML｜invoke name=\"bash\"></｜DSML｜invoke></｜DSML｜tool_calls>"

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout=180):
        assert request.full_url == "http://127.0.0.1:9/v1/chat/completions"
        payload = json.loads(request.data.decode())
        assert payload["model"] == DEEPSEEK_FLASH
        body = json.dumps(
            {
                "model": DEEPSEEK_FLASH,
                "runtime": {"provider": "deepseek", "model": DEEPSEEK_FLASH},
                "choices": [{"message": {"content": dsml}}],
            }
        ).encode()
        return Response(body)

    result = answer_agent(
        directory,
        tmp_path,
        agent,
        "ping",
        api_base="http://127.0.0.1:9",
        api_key="gw-key",
        opener=opener,
        session_key="panel:general",
        principal_model=DEEPSEEK_FLASH,
    )
    assert result["reply"].strip()
    assert "DSML" not in result["reply"]
    assert "tool call" in result["reply"].lower()


def test_gateway_retries_once_on_unknown_execution_409():
    request = completion_request(
        "http://127.0.0.1:9",
        "gw",
        "ui-reverse",
        DEEPSEEK_FLASH,
        [{"role": "user", "content": "hi"}],
        "deepseek",
    )
    attempts = {"n": 0}
    body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    class FakeResponse:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(req, timeout=180):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                None,
                io.BytesIO(b'{"error":{"message":"unknown_execution"}}'),
            )
        return FakeResponse(body)

    text, failure, runtime = gateway_reply(request, opener, "gw-key")
    assert attempts["n"] == 2
    assert text == "ok"
    assert not failure