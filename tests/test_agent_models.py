from pathlib import Path

import pytest

from hermes_swarm.agent_models import (
    DEFAULT_PRINCIPAL,
    DEFAULT_QA,
    AgentModelError,
    connected_chat_models,
    load_agent_models,
    save_agent_models,
)
from hermes_swarm.bot_agents import FLASH_MODEL
from hermes_swarm.model_catalog import HYDROGEN_MODEL, read_provider_key, save_provider_key


def test_defaults_keep_flash_principal_and_qa(tmp_path: Path):
    row = load_agent_models(tmp_path, "ui-reverse")
    assert row["principal"] == FLASH_MODEL == DEFAULT_PRINCIPAL
    assert row["qa"] == DEFAULT_QA == "deepseek-flash"
    assert row["qa_enabled"] is False
    assert row["qa_rounds"] == 1


def test_cannot_save_the_same_principal_and_qa(tmp_path: Path):
    with pytest.raises(AgentModelError, match="cannot be the same"):
        save_agent_models(tmp_path, "general", principal=HYDROGEN_MODEL, qa=HYDROGEN_MODEL)


def test_connected_chat_models_only_include_providers_with_keys(tmp_path: Path):
    save_provider_key(tmp_path, "gemini", "gemini-test-key-value")
    save_provider_key(tmp_path, "deepseek", "deepseek-test-key-value")
    rows = connected_chat_models(tmp_path)
    providers = {item["provider"] for item in rows}
    ids = {item["id"] for item in rows}
    assert providers == {"gemini", "deepseek"}
    assert "gemini-4-hydrogen" in ids
    assert "deepseek-flash" in ids
    assert not any(item["provider"] == "openai" for item in rows)
    save_provider_key(tmp_path, "openai", "openai-test-key-value")
    assert read_provider_key(tmp_path, "openai") == "openai-test-key-value"
