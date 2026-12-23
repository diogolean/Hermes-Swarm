from hermes_swarm.bot_agents import resolve_prompt_models


def test_use_model_as_judge_for_one_turn():
    catalog = [
        {"id": "deepseek-flash", "provider": "deepseek"},
        {"id": "gemini-4-hydrogen", "provider": "gemini"},
    ]
    overrides, text, notes = resolve_prompt_models(
        "Please summarize.\nuse gemini-4-hydrogen as judge",
        catalog=catalog,
        connected_providers={"deepseek", "gemini"},
    )
    assert overrides.get("qa") == "gemini-4-hydrogen"
    assert "judge" not in text.lower() or "summarize" in text
    assert notes


def test_use_a_skill_does_not_switch_models():
    catalog = [
        {"id": "openai/gpt-6.2-sol", "provider": "openrouter"},
        {"id": "openai/o3", "provider": "openrouter"},
    ]
    overrides, text, notes = resolve_prompt_models(
        "Use a skill res.\n\nGenerate BUILD.md from the screenshots.",
        catalog=catalog,
        connected_providers={"openrouter"},
    )
    assert overrides == {}
    assert not notes
    assert "skill res" in text