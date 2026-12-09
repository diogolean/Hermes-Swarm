"""Panel chat must honor the session model and prefer direct provider APIs."""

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


def test_run_complete_uses_direct_deepseek_when_key_present(tmp_path: Path):
    save_provider_key(tmp_path, "deepseek", "sk-test-key")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="general", name="Cadu", description="", instructions="")
    directory.agents["general"] = agent

    seen: dict[str, str] = {}

    def fake_direct(provider, model, messages, key, *, opener, images=None, runtime=None):
        seen["provider"] = provider
        seen["model"] = model
        if runtime is not None:
            runtime["provider"] = provider
            runtime["model"] = model
        return "direct-reply"

    with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
        result = answer_agent(
            directory,
            tmp_path,
            agent,
            "ping",
            api_base="http://127.0.0.1:9",
            api_key="gw-key",
            opener=mock.Mock(),
            session_key="panel:general",
            principal_model=DEEPSEEK_FLASH,
        )
    assert result["reply"].startswith("direct-reply")
    assert seen["provider"] == "deepseek"
    assert seen["model"] == DEEPSEEK_FLASH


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