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


def test_may_save_the_same_principal_and_qa(tmp_path: Path):
    row = save_agent_models(tmp_path, "general", principal=HYDROGEN_MODEL, qa=HYDROGEN_MODEL)
    assert row["principal"] == HYDROGEN_MODEL
    assert row["qa"] == HYDROGEN_MODEL


def test_connected_chat_models_only_include_providers_with_keys(tmp_path: Path):
    import json

    phrase = "openai-test-key-value"

    def opener(request, timeout=20):
        del timeout
        url = request.full_url
        if "openai.com" in url:
            assert request.get_header("Authorization") == f"Bearer {phrase}"
            return type(
                "Resp",
                (),
                {
                    "__enter__": lambda self: self,
                    "__exit__": lambda *args: False,
                    "read": lambda self: json.dumps({"data": [{"id": "gpt-4.1-mini"}]}).encode(),
                },
            )()
        if "generativelanguage" in url:
            return type(
                "Resp",
                (),
                {
                    "__enter__": lambda self: self,
                    "__exit__": lambda *args: False,
                    "read": lambda self: json.dumps(
                        {
                            "models": [
                                {"name": "models/gemini-4-hydrogen", "displayName": "Hydrogen", "supportedGenerationMethods": ["generateContent"]}
                            ]
                        }
                    ).encode(),
                },
            )()
        if "deepseek.com" in url:
            return type(
                "Resp",
                (),
                {
                    "__enter__": lambda self: self,
                    "__exit__": lambda *args: False,
                    "read": lambda self: json.dumps({"data": [{"id": "deepseek-chat"}]}).encode(),
                },
            )()
        raise AssertionError(url)

    save_provider_key(tmp_path, "gemini", "gemini-test-key-value")
    save_provider_key(tmp_path, "deepseek", "deepseek-test-key-value")
    rows = connected_chat_models(tmp_path, opener=opener)
    providers = {item["provider"] for item in rows}
    ids = {item["id"] for item in rows}
    assert providers == {"gemini", "deepseek"}
    assert "gemini-4-hydrogen" in ids
    assert "deepseek-chat" in ids or "deepseek-flash" in ids
    assert not any(item["provider"] == "openai" for item in rows)
    save_provider_key(tmp_path, "openai", phrase)
    rows = connected_chat_models(tmp_path, opener=opener)
    assert any(item["id"] == "gpt-4.1-mini" for item in rows)
    assert phrase not in json.dumps(rows)
