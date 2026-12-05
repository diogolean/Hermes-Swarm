"""Router decisions, validation, and escalation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from master_hermes.router.config import ConfigError, load_settings
from master_hermes.router.decide import decide
from master_hermes.router.escalate import escalate
from master_hermes.router.plan import invocation_plan
from master_hermes.router.record import record_decision
from master_hermes.router.validate import validate_response


def _settings(**overrides: str):
    env = {
        "ROUTING_MODE": "auto",
        "ECONOMY_PROVIDER": "openrouter",
        "ECONOMY_MODEL": "operator-economy",
        "STRONG_PROVIDER": "anthropic",
        "STRONG_MODEL": "operator-strong",
        "SPECIALIST_PROVIDER": "openrouter",
        "SPECIALIST_MODEL": "operator-specialist",
        "OPENAI_COMPATIBLE_BASE_URL": "",
        "OPENAI_COMPATIBLE_API_KEY": "",
        "ROUTER_MAX_ESCALATIONS": "1",
        "ROUTER_ESCALATE_ON_TECHNICAL": "false",
        "ROUTER_LOG_PATH": "",
    }
    env.update(overrides)
    return load_settings(env)


def test_auto_uses_economy_for_ordinary_work():
    decision = decide("Summarize the meeting notes.", _settings())
    assert decision.status == "selected"
    assert decision.slot == "economy"
    assert decision.model == "operator-economy"


def test_auto_uses_strong_for_a_complex_task():
    decision = decide("Write a threat model for the gateway.", _settings())
    assert decision.slot == "strong"
    assert decision.provider == "anthropic"


def test_auto_uses_specialist_for_media_wording():
    decision = decide("Transcribe this audio and draft a thumbnail.", _settings())
    assert decision.slot == "specialist"


def test_long_prompt_is_strong():
    decision = decide("x" * 4000, _settings())
    assert decision.slot == "strong"


def test_profile_bias_replaces_only_economy():
    ordinary = decide("hello", _settings(), economy_bias="specialist")
    hard = decide("Root cause this race condition.", _settings(), economy_bias="specialist")
    assert ordinary.slot == "specialist"
    assert hard.slot == "strong"


def test_unconfigured_slot_does_not_invent_a_model():
    decision = decide("hello", _settings(ECONOMY_PROVIDER="", ECONOMY_MODEL=""))
    assert decision.status == "unconfigured"
    assert decision.model == ""


def test_unknown_provider_is_rejected():
    with pytest.raises(ConfigError):
        _settings(ECONOMY_PROVIDER="not-a-hermes-provider", ECONOMY_MODEL="x")


def test_provider_alias_resolves_to_canonical_name():
    decision = decide("hello", _settings(ECONOMY_PROVIDER="or"))
    assert decision.provider == "openrouter"


def test_custom_provider_requires_a_base_url():
    settings = _settings(ECONOMY_PROVIDER="custom", ECONOMY_MODEL="operator-local")
    decision = decide("hello", settings)
    assert decision.status == "rejected"
    assert "OPENAI_COMPATIBLE_BASE_URL" in decision.reason


def test_custom_provider_rejects_embedded_credentials():
    with pytest.raises(ConfigError):
        _settings(OPENAI_COMPATIBLE_BASE_URL="https://user:secret@example.com/v1")


def test_custom_plan_names_the_key_variable_and_does_not_copy_it():
    settings = _settings(
        ECONOMY_PROVIDER="custom",
        ECONOMY_MODEL="operator-local",
        OPENAI_COMPATIBLE_BASE_URL="http://127.0.0.1:8000/v1",
        OPENAI_COMPATIBLE_API_KEY="test-key",
    )
    decision = decide("hello", settings)
    plan = invocation_plan(decision, "hello", profile="general")
    encoded = json.dumps(plan)
    assert "test-key" not in encoded
    assert plan["env_refs"]["OPENAI_BASE_URL"] == "http://127.0.0.1:8000/v1"
    assert plan["env_refs"]["OPENAI_API_KEY"] == "OPENAI_COMPATIBLE_API_KEY"
    assert plan["argv"][:4] == ["hermes", "-p", "general", "--provider"]


def test_manual_mode_requires_an_explicit_choice():
    decision = decide("hello", _settings(ROUTING_MODE="manual"))
    assert decision.status == "rejected"


def test_manual_slot_and_override():
    settings = _settings(ROUTING_MODE="manual")
    by_slot = decide("hello", settings, slot="strong")
    by_name = decide("hello", settings, provider="or", model="operator-picked")
    assert by_slot.slot == "strong"
    assert by_name.provider == "openrouter"
    assert by_name.model == "operator-picked"


def test_escalation_happens_once_and_then_stops():
    settings = _settings()
    first = decide("hello", settings)
    validation = validate_response({"content": "", "finish_reason": "stop"})
    assert validation.kind == "incomplete"
    second = escalate("hello", settings, first, validation)
    assert second is not None
    assert second.slot == "strong"
    assert second.escalation == 1
    again = escalate("hello", settings, second, validation)
    assert again is None


def test_technical_failure_does_not_escalate_by_default():
    settings = _settings()
    first = decide("hello", settings)
    validation = validate_response({"error": {"message": "overloaded"}})
    assert validation.kind == "technical"
    assert escalate("hello", settings, first, validation) is None


def test_technical_escalation_is_opt_in():
    settings = _settings(ROUTER_ESCALATE_ON_TECHNICAL="true")
    first = decide("hello", settings)
    validation = validate_response({"error": {"message": "overloaded"}})
    nxt = escalate("hello", settings, first, validation)
    assert nxt is not None and nxt.slot == "strong"


def test_invalid_tool_call_is_rejected():
    payload = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": "{not json"}}
                    ],
                },
            }
        ]
    }
    assert validate_response(payload).kind == "tool_call"


def test_valid_tool_call_passes():
    payload = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": "{\"path\": \"a\"}"}}
                    ],
                },
            }
        ]
    }
    assert validate_response(payload).ok


def test_structured_output_must_be_json_when_requested():
    bad = validate_response({"content": "sure", "finish_reason": "stop"}, expect_json=True)
    good = validate_response({"content": "{\"ok\": true}", "finish_reason": "stop"}, expect_json=True)
    assert bad.kind == "structured"
    assert good.ok


def test_length_finish_is_incomplete():
    result = validate_response({"content": "partial", "finish_reason": "length"})
    assert result.kind == "incomplete"


def test_retry_budget_cannot_be_unbounded():
    with pytest.raises(ConfigError):
        _settings(ROUTER_MAX_ESCALATIONS="100")


def test_decision_log_redacts_secrets(tmp_path: Path):
    settings = _settings(ROUTER_LOG_PATH=str(tmp_path / "decisions.jsonl"))
    decision = decide("hello", settings)
    token = "sk-" + ("a" * 24)
    record_decision(settings.log_path, decision, task=f"use {token}")
    text = Path(settings.log_path).read_text(encoding="utf-8")
    assert token not in text
    assert "[redacted]" in text


def test_half_configured_slot_is_an_error():
    with pytest.raises(ConfigError):
        _settings(STRONG_PROVIDER="openrouter", STRONG_MODEL="")
