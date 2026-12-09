from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, answer_agent
from hermes_swarm.bot_agents import parse_per_turn_models
from hermes_swarm.qa import parse_verdict, run_qa_turn


def test_qa_and_modelo_commands_do_not_persist():
    text = "/qa deepseek-v4-pro\n/modelo gemini-4-hydrogen\nPlease inspect the zip."
    overrides, cleaned = parse_per_turn_models(text)
    assert overrides == {"qa": "deepseek-v4-pro", "principal": "gemini-4-hydrogen"}
    assert cleaned == "Please inspect the zip."


def test_qa_review_corrects_once_with_mock_models():
    calls: list[str] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        calls.append(model)
        prompt = messages[-1]["content"]
        if prompt.startswith("You are the QA judge"):
            return {
                "text": '{"scores": {"evidence": 4}, "errors": [{"issue": "missing flow", "evidence": {"file": "01.png", "excerpt": "no CTA"}}], "unsupported_claims": ["onboarding is one tap"], "verdict": "review"}',
                "tokens": {"prompt": 10, "completion": 8},
                "cost": "0.01",
            }
        if "Correct your previous reply once" in prompt:
            return {"text": "Corrected: the CTA is missing on 01.png.", "tokens": {"prompt": 12, "completion": 6}, "cost": "0.02"}
        return {"text": "First draft with no evidence.", "tokens": {"prompt": 5, "completion": 5}, "cost": "0.01"}

    result = run_qa_turn(
        request="reverse this screen",
        reply="First draft with no evidence.",
        principal="gemini-4-hydrogen",
        qa_model="deepseek-flash",
        rounds=1,
        files=["01.png"],
        skill_text="# res\n## Checklist\n- Cite the screenshot file\n",
        complete=complete,
    )
    assert result["verdict"]["verdict"] == "review"
    assert "01.png" in result["verdict"]["errors"][0]["evidence"]["file"]
    assert result["changed"].startswith("Corrected:")
    assert result["reply"].startswith("Corrected:")
    assert calls == ["deepseek-flash", "gemini-4-hydrogen"]


def test_qa_same_model_as_principal_is_allowed():
    models: list[str] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        models.append(model)
        prompt = messages[-1]["content"]
        if prompt.startswith("You are the QA judge"):
            return {
                "text": '{"scores": {"evidence": 9}, "errors": [], "unsupported_claims": [], "verdict": "approve"}',
                "tokens": {"prompt": 3, "completion": 2},
            }
        return {"text": "draft", "tokens": {"prompt": 2, "completion": 2}}

    result = run_qa_turn(
        request="hello",
        reply="draft",
        principal="deepseek-flash",
        qa_model="deepseek-flash",
        rounds=1,
        files=[],
        skill_text="",
        complete=complete,
    )
    assert result["verdict"]["verdict"] == "approve"
    assert models == ["deepseek-flash"]


def test_qa_approve_skips_correction():
    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        del model
        return {
            "text": '{"scores": {"evidence": 9}, "errors": [], "unsupported_claims": [], "verdict": "approve"}',
            "tokens": {"prompt": 3, "completion": 2},
        }

    result = run_qa_turn(
        request="hello",
        reply="ok",
        principal="gemini-4-hydrogen",
        qa_model="deepseek-flash",
        rounds=2,
        files=[],
        skill_text="",
        complete=complete,
    )
    assert result["verdict"]["verdict"] == "approve"
    assert result["changed"] == ""
    assert result["reply"] == "ok"


def test_answer_agent_saves_qa_footer_with_mock_models(tmp_path: Path):
    from hermes_swarm.agent_models import save_agent_models
    from hermes_swarm.model_catalog import HYDROGEN_MODEL

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="general", name="Cadu", description="", instructions="")
    directory.agents["general"] = agent
    save_agent_models(
        tmp_path,
        "general",
        principal=HYDROGEN_MODEL,
        qa="deepseek-flash",
        qa_enabled=False,
        qa_rounds=1,
    )
    calls: list[str] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        calls.append(model)
        prompt = messages[-1]["content"]
        if prompt.startswith("You are the QA judge"):
            return {
                "text": '{"scores": {"clarity": 6}, "errors": [{"issue": "no file", "evidence": {"file": "a.png", "excerpt": ""}}], "unsupported_claims": [], "verdict": "review"}',
                "tokens": {"prompt": 4, "completion": 4},
                "cost": "0.01",
            }
        if "Correct your previous reply once" in prompt:
            return {"text": "Fixed with a.png as evidence.", "tokens": {"prompt": 4, "completion": 3}}
        return {"text": "Draft.", "tokens": {"prompt": 2, "completion": 2}}

    result = answer_agent(
        directory,
        tmp_path,
        agent,
        "hello",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=None,
        qa=True,
        files=["a.png"],
        complete=complete,
    )
    assert "Fixed with a.png" in result["reply"]
    assert "Judge (deepseek-flash): review" in result["reply"]
    assert result["qa"]["verdict"] == "review"
    assert calls[0] == "gemini-4-hydrogen"
    assert "deepseek-flash" in calls


def test_answer_agent_reports_qa_progress_hook(tmp_path: Path):
    from hermes_swarm.agent_models import save_agent_models
    from hermes_swarm.model_catalog import HYDROGEN_MODEL

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    agent = Agent(id="general", name="Cadu", description="", instructions="")
    directory.agents["general"] = agent
    save_agent_models(
        tmp_path,
        "general",
        principal=HYDROGEN_MODEL,
        qa="deepseek-flash",
        qa_enabled=True,
        qa_rounds=1,
    )
    phases: list[tuple[str, str]] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        prompt = messages[-1]["content"]
        if prompt.startswith("You are the QA judge"):
            return {
                "text": '{"scores": {"clarity": 8}, "errors": [], "unsupported_claims": [], "verdict": "approve"}',
                "tokens": {"prompt": 4, "completion": 4},
            }
        return {"text": "Draft.", "tokens": {"prompt": 2, "completion": 2}}

    answer_agent(
        directory,
        tmp_path,
        agent,
        "hello",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=None,
        qa=False,
        complete=complete,
        progress_hook=lambda phase, model: phases.append((phase, model)),
    )
    assert ("evaluating", "deepseek-flash") in phases


def test_qa_turn_reports_evaluating_phase():
    phases: list[tuple[str, str]] = []

    def complete(model: str, messages: list[dict[str, str]]) -> dict:
        del messages
        return {
            "text": '{"scores": {"evidence": 9}, "errors": [], "unsupported_claims": [], "verdict": "approve"}',
            "tokens": {"prompt": 3, "completion": 2},
        }

    run_qa_turn(
        request="hello",
        reply="ok",
        principal="gemini-4-hydrogen",
        qa_model="deepseek-flash",
        rounds=1,
        files=[],
        skill_text="",
        complete=complete,
        on_phase=lambda phase, model: phases.append((phase, model)),
    )
    assert phases == [("evaluating", "deepseek-flash")]


def test_parse_verdict_rejects_unknown_status():
    try:
        parse_verdict('{"verdict": "maybe"}')
    except Exception as exc:
        assert "approve or review" in str(exc)
    else:
        raise AssertionError("expected verdict error")
