"""Provider execution with fake transports. No live credential is read."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from hermes_swarm.inference.deepseek import estimate_cost, is_peak
from hermes_swarm.inference.errors import (
    AuthenticationError,
    ProviderNotVerified,
    ProviderTimeout,
    RateLimitError,
)
from hermes_swarm.inference.openai_chat import HttpResponse, OpenAIChatClient
from hermes_swarm.inference.registry import build_client, get_spec
from hermes_swarm.inference.usage import Completion, Usage
from hermes_swarm.router.config import ConfigError, load_settings
from hermes_swarm.router.execute import execute_task
from hermes_swarm.secrets import secret_availability


def _plant() -> str:
    return "sk-" + ("m" * 24)


class FakeTransport:
    def __init__(self, status: int = 200, body: bytes = b"{}", raises: Exception | None = None):
        self.status = status
        self.body = body
        self.raises = raises
        self.calls: list[dict] = []

    def request(self, method, url, headers, body, timeout):
        self.calls.append(
            {"method": method, "url": url, "headers": dict(headers), "body": body, "timeout": timeout}
        )
        if self.raises is not None:
            raise self.raises
        return HttpResponse(self.status, self.body)


class Scripted:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def complete(self, **kwargs):
        self.calls.append(kwargs)
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _completion(content: str, model: str = "deepseek-flash") -> Completion:
    return Completion(
        provider="deepseek",
        model=model,
        content=content,
        finish_reason="stop",
        usage=Usage(prompt_tokens=7, completion_tokens=1, total_tokens=8, cache_miss_tokens=7),
        estimated_cost_usd="0.0000000016",
        cost_basis="test",
    )


def _settings(tmp_path, **overrides: str):
    env = {
        "ROUTING_MODE": "auto",
        "ECONOMY_PROVIDER": "deepseek",
        "ECONOMY_MODEL": "deepseek-flash",
        "STRONG_PROVIDER": "deepseek",
        "STRONG_MODEL": "deepseek-v4-pro",
        "SPECIALIST_PROVIDER": "deepseek",
        "SPECIALIST_MODEL": "deepseek-flash",
        "ROUTER_MAX_ESCALATIONS": "1",
        "ROUTER_LOG_PATH": str(tmp_path / "decisions.jsonl"),
        "DEEPSEEK_THINKING": "disabled",
        "HERMES_SWARM_APPLY_DEEPSEEK_DEFAULTS": "0",
    }
    env.update(overrides)
    return load_settings(env)


def test_secret_availability_reports_presence_without_the_value():
    planted = _plant()
    report = secret_availability(
        "DEEPSEEK_API_KEY",
        {
            "DEEPSEEK_API_KEY": planted,
            "CLOUD_AGENT_INJECTED_SECRET_NAMES": "DEEPSEEK_API_KEY",
        },
    )
    encoded = json.dumps(report)
    assert report == {
        "name": "DEEPSEEK_API_KEY",
        "present": True,
        "injected": True,
        "source": "process-environment",
    }
    assert planted not in encoded


def test_deepseek_defaults_apply_only_when_the_key_is_present():
    planted = _plant()
    configured = load_settings({"DEEPSEEK_API_KEY": planted})
    assert configured.economy.provider == "deepseek"
    assert configured.economy.model == "deepseek-flash"
    assert configured.specialist.model == "deepseek-flash"
    assert configured.strong.model == "deepseek-v4-pro"
    assert planted not in repr(configured)
    empty = load_settings({})
    assert empty.economy.model == ""
    suppressed = load_settings(
        {"DEEPSEEK_API_KEY": planted, "HERMES_SWARM_APPLY_DEEPSEEK_DEFAULTS": "0"}
    )
    assert suppressed.economy.model == ""


def test_authentication_header_and_rejected_key_are_not_logged():
    planted = _plant()
    transport = FakeTransport(status=401, body=f"bad {planted}".encode())
    client = OpenAIChatClient(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key=planted,
        transport=transport,
    )
    with pytest.raises(AuthenticationError) as caught:
        client.complete(model="deepseek-flash", messages=[{"role": "user", "content": "ping"}])
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {planted}"
    assert planted not in str(caught.value)
    assert "HTTP 401" in str(caught.value)
    assert len(transport.calls) == 1


def test_successful_response_reports_usage_and_cost():
    payload = {
        "model": "deepseek-flash",
        "choices": [
            {"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": 7,
            "completion_tokens": 1,
            "total_tokens": 8,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 7,
        },
    }
    transport = FakeTransport(body=json.dumps(payload).encode())
    client = OpenAIChatClient(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key=_plant(),
        transport=transport,
        cost_for=estimate_cost,
    )
    moment = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    completion = client.complete(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "ping"}],
        extra_body={"thinking": {"type": "disabled"}},
    )
    completion = Completion(
        provider=completion.provider,
        model=completion.model,
        content=completion.content,
        finish_reason=completion.finish_reason,
        usage=completion.usage,
        latency_ms=completion.latency_ms,
        estimated_cost_usd=estimate_cost("deepseek-flash", completion.usage, moment)[0],
        cost_basis=estimate_cost("deepseek-flash", completion.usage, moment)[1],
    )
    assert completion.content == "pong"
    assert completion.usage.cache_miss_tokens == 7
    assert completion.estimated_cost_usd is not None
    assert transport.calls[0]["url"] == "https://api.deepseek.com/chat/completions"
    sent = json.loads(transport.calls[0]["body"])
    assert sent["thinking"] == {"type": "disabled"}
    assert "api_key" not in sent


def test_timeout_and_rate_limit_do_not_retry():
    timeout_transport = FakeTransport(raises=ProviderTimeout("the provider timed out"))
    client = OpenAIChatClient(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key=_plant(),
        transport=timeout_transport,
    )
    with pytest.raises(ProviderTimeout):
        client.complete(model="deepseek-flash", messages=[{"role": "user", "content": "ping"}])
    assert len(timeout_transport.calls) == 1

    limited = FakeTransport(status=429, body=b"slow down")
    limited_client = OpenAIChatClient(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key=_plant(),
        transport=limited,
    )
    with pytest.raises(RateLimitError):
        limited_client.complete(model="deepseek-flash", messages=[{"role": "user", "content": "ping"}])
    assert len(limited.calls) == 1


def test_tool_call_and_stream_are_parsed():
    tool_payload = {
        "model": "deepseek-flash",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": "{\"city\":\"Recife\"}"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
    }
    transport = FakeTransport(body=json.dumps(tool_payload).encode())
    client = OpenAIChatClient(
        provider="deepseek", base_url="https://api.deepseek.com", api_key=_plant(), transport=transport
    )
    completion = client.complete(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "weather"}],
        tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
    )
    assert completion.tool_calls[0]["function"]["name"] == "get_weather"

    stream = (
        'data: {"model":"deepseek-flash","choices":[{"delta":{"content":"pon"},"finish_reason":null}]}\n\n'
        'data: {"model":"deepseek-flash","choices":[{"delta":{"content":"g"},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4,'
        '"prompt_cache_hit_tokens":0,"prompt_cache_miss_tokens":3}}\n\n'
        "data: [DONE]\n\n"
    )
    stream_transport = FakeTransport(body=stream.encode())
    stream_client = OpenAIChatClient(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key=_plant(),
        transport=stream_transport,
    )
    streamed = stream_client.complete(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert streamed.content == "pong"
    assert streamed.finish_reason == "stop"
    assert streamed.usage.total_tokens == 4


def test_economy_escalates_once_to_strong(tmp_path):
    client = Scripted([_completion(""), _completion("pong", model="deepseek-v4-pro")])
    execution = execute_task(
        "Summarize the note.",
        _settings(tmp_path),
        clients={"deepseek": client},
        env={},
    )
    assert execution.escalated
    assert execution.ok
    assert [call["model"] for call in client.calls] == ["deepseek-flash", "deepseek-v4-pro"]
    assert client.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert len(client.calls) == 2


def test_strong_failure_does_not_call_again(tmp_path):
    client = Scripted([_completion("")])
    execution = execute_task(
        "Write a threat model for the gateway.",
        _settings(tmp_path),
        clients={"deepseek": client},
        env={},
    )
    assert not execution.escalated
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "deepseek-v4-pro"


def test_rate_limit_uses_a_different_provider_once(tmp_path):
    primary = Scripted([RateLimitError("deepseek returned HTTP 429. The client does not retry.")])
    fallback = Scripted([_completion("pong")])
    execution = execute_task(
        "hello",
        _settings(tmp_path, FALLBACK_PROVIDER="openrouter", FALLBACK_MODEL="operator-fallback"),
        clients={"deepseek": primary, "openrouter": fallback},
        env={},
    )
    assert execution.fallback_used
    assert execution.ok
    assert len(primary.calls) == 1
    assert fallback.calls[0]["model"] == "operator-fallback"
    assert not execution.escalated


def test_unverified_fallback_is_not_called(tmp_path):
    primary = Scripted([ProviderTimeout("the provider timed out")])
    execution = execute_task(
        "hello",
        _settings(tmp_path, FALLBACK_PROVIDER="openrouter", FALLBACK_MODEL="operator-fallback"),
        clients={"deepseek": primary},
        env={"OPENROUTER_API_KEY": _plant()},
    )
    assert execution.attempts[-1].kind == "not_verified"
    assert len(primary.calls) == 1
    assert _plant() not in json.dumps(execution.as_dict())


def test_declared_providers_are_not_called_even_with_a_key():
    planted = _plant()
    for name in ("openrouter", "together", "fal"):
        with pytest.raises(ProviderNotVerified) as caught:
            build_client(name, {get_spec(name).auth_env: planted})
        assert planted not in str(caught.value)
        assert get_spec(name).verified is False
    with pytest.raises(ConfigError):
        load_settings({"FALLBACK_PROVIDER": "fal", "FALLBACK_MODEL": "flux"})


def test_log_and_result_do_not_contain_the_credential(tmp_path, monkeypatch):
    planted = _plant()
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", planted)
    client = Scripted([_completion(f"answer {planted}")])
    execution = execute_task("hello", _settings(tmp_path), clients={"deepseek": client}, env={})
    text = (tmp_path / "decisions.jsonl").read_text(encoding="utf-8")
    assert planted not in text
    assert planted not in json.dumps(execution.as_dict())
    assert "[redacted]" in text


def test_published_deepseek_rates_follow_the_peak_window():
    usage = Usage(cache_hit_tokens=0, cache_miss_tokens=1_000_000, completion_tokens=1_000_000)
    saturday = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
    wednesday_peak = datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)
    wednesday_gap = datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc)
    assert is_peak(saturday) is False
    assert is_peak(wednesday_peak) is True
    assert is_peak(wednesday_gap) is False
    cost, basis = estimate_cost("deepseek-flash", usage, saturday)
    assert cost == "0.7500000000"
    assert "off-peak" in basis
    assert estimate_cost("unknown-model", usage, saturday)[0] is None
