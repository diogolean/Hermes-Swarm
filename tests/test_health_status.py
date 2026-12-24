"""Compact health-status snapshot for the general agent."""

from __future__ import annotations

from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, answer_agent
from hermes_swarm.health_status import compact_digest, load_status, public_view, write_status


def test_healthy_status_is_not_injected():
    assert compact_digest({"status": "healthy", "issues": []}) == ""
    digest = compact_digest(
        {
            "status": "failing",
            "issues": [{"id": "panel-service", "summary": "hermes-swarm-bot is inactive."}],
            "pending_restart": True,
            "pending_restart_reason": "Restart needs operator approval.",
        }
    )
    assert "hermes-swarm-bot is inactive." in digest
    assert "developer" in digest
    assert "raw" not in digest.lower()


def test_general_sees_degraded_health_and_automation_does_not(tmp_path: Path):
    write_status(
        tmp_path,
        {
            "status": "failing",
            "issues": [{"id": "docker-gateway", "severity": "error", "summary": "gateway container is not running."}],
            "pending_restart": False,
        },
    )
    seen: dict[str, str] = {}

    def complete(model, messages):
        seen[messages[-1]["content"][:12]] = messages[-1]["content"]
        seen["last"] = messages[-1]["content"]
        return {"text": "ok", "model": model, "runtime": {"provider": "deepseek", "model": model}}

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    general = Agent(id="general", name="HERDZ", description="", instructions="")
    automation = Agent(id="automation", name="Automation", description="", instructions="")
    directory.agents["general"] = general
    directory.agents["automation"] = automation
    answer_agent(directory, tmp_path, general, "hello", api_base="http://127.0.0.1:9", api_key="", opener=None, complete=complete)
    assert "gateway container is not running." in seen["last"]
    answer_agent(directory, tmp_path, automation, "hello", api_base="http://127.0.0.1:9", api_key="", opener=None, complete=complete)
    assert "gateway container is not running." not in seen["last"]
    view = public_view(tmp_path)
    assert view["status"] == "failing"
    assert load_status(tmp_path)["issues"]
