from unittest import mock

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, answer_agent
from hermes_swarm.model_catalog import save_provider_key
from hermes_swarm.model_guarantee import mismatch_banner, models_equivalent


def test_models_equivalent_aliases():
    assert models_equivalent("deepseek-flash", "deepseek-chat")
    assert models_equivalent("gemini-4-hydrogen", "models/gemini-4-hydrogen")
    assert not models_equivalent("gemini-4-hydrogen", "deepseek-flash")


def test_mismatch_banner_only_when_different():
    assert "mismatch" in mismatch_banner("gemini-4-hydrogen", "deepseek-flash", "deepseek").lower()
    assert mismatch_banner("gemini-4-hydrogen", "gemini-4-hydrogen", "gemini") == ""


def test_answer_agent_flags_model_mismatch(tmp_path):
    save_provider_key(tmp_path, "gemini", "gemini-test-key-1")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="general", name="Cadu", description="", instructions="")
    directory.agents["general"] = agent

    def fake_direct(provider, model, messages, key, *, opener, images=None, runtime=None):
        if runtime is not None:
            runtime.update(
                {
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "prompt_tokens": "10",
                    "completion_tokens": "5",
                    "cost": "0.0001",
                    "cost_estimated": "1",
                }
            )
        return "ok"

    with mock.patch("hermes_swarm.skills.requested_skills_context", return_value=""):
        with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
            result = answer_agent(
                directory,
                tmp_path,
                agent,
                "hi",
                api_base="http://127.0.0.1:9",
                api_key="",
                opener=mock.Mock(),
                principal_model="gemini-4-hydrogen",
                catalog_models=[{"id": "gemini-4-hydrogen", "provider": "gemini"}],
            )
    assert result["model_mismatch"] is True
    assert "mismatch" in result["reply"].lower()


def test_openai_and_deepseek_mocks_record_provider(tmp_path):
    for provider, model, served in (
        ("openai", "gpt-4o-mini", "gpt-4o-mini"),
        ("deepseek", "deepseek-flash", "deepseek-flash"),
    ):
        save_provider_key(tmp_path, provider, "provider-test-key-1")
        directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
        agent = Agent(id="general", name="Cadu", description="", instructions="")
        directory.agents["general"] = agent

        def fake_direct(prov, chosen, messages, key, *, opener, images=None, runtime=None):
            if runtime is not None:
                runtime.update(
                    {
                        "provider": provider,
                        "model": served,
                        "prompt_tokens": "3",
                        "completion_tokens": "2",
                    }
                )
            return "pong"

        with mock.patch("hermes_swarm.skills.requested_skills_context", return_value=""):
            with mock.patch("hermes_swarm.model_catalog.complete_direct", side_effect=fake_direct):
                result = answer_agent(
                    directory,
                    tmp_path,
                    agent,
                    "ping",
                    api_base="http://127.0.0.1:9",
                    api_key="",
                    opener=mock.Mock(),
                    principal_model=model,
                    catalog_models=[{"id": model, "provider": provider}],
                )
        assert result["served_provider"] == provider
        assert result["served_model"] == served