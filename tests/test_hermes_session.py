"""Hermes session launch stays isolated and does not put a key on the argv."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_swarm.inference.health import check_providers
from hermes_swarm.hermes_session import (
    SessionError,
    assert_isolated_home,
    build_argv,
    parse_session_id,
    run_turn,
)
from hermes_swarm.router.decide import Decision


def _decision(**overrides: str) -> Decision:
    fields = {
        "mode": "auto",
        "task_class": "ordinary",
        "slot": "economy",
        "provider": "deepseek",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com",
        "reason": "test",
        "status": "selected",
        "escalation": 0,
        "escalated_from": "",
        "profile": "general",
    }
    fields.update(overrides)
    return Decision(**fields)


def test_argv_names_the_profile_and_model_and_not_a_key(tmp_path: Path):
    argv = build_argv(_decision(), profile="general", query_file=tmp_path / "query.txt")
    assert argv[1:7] == ["-p", "general", "--provider", "deepseek", "-m", "deepseek-flash"]
    assert "chat" in argv
    assert "--api-key" not in argv
    assert "sk-" not in " ".join(argv)
    assert "--query-file" in argv


def test_image_path_is_absolute(tmp_path: Path):
    image = tmp_path / "red.png"
    image.write_bytes(b"png")
    argv = build_argv(_decision(), profile="general", query_file=tmp_path / "query.txt", image=image)
    assert str(image.resolve()) in argv


def test_default_hermes_home_is_refused():
    with pytest.raises(SessionError):
        assert_isolated_home(Path.home() / ".hermes")


def test_run_turn_uses_an_isolated_home_and_redacts_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-secret-value")
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = "pong unit-test-secret-value"
        stderr = "session_id: abc123\n"

    def runner(argv, env):
        calls.append(argv)
        assert env["HERMES_HOME"] == str(tmp_path)
        assert "unit-test-secret-value" not in argv
        return Result()

    turn = run_turn(
        _decision(),
        "say pong",
        profile="general",
        home=tmp_path,
        runner=runner,
        install_profile=False,
        hermes_bin="hermes",
    )
    assert calls and calls[0][0] == "hermes"
    assert turn.session_id == "abc123"
    assert turn.response == "pong [redacted]"
    assert "unit-test-secret-value" not in turn.response
    assert parse_session_id("noise\nsession_id: xyz\n") == "xyz"


def test_profile_credential_is_written_mode_600_and_not_returned(tmp_path: Path):
    from hermes_swarm.hermes_session import seed_profile_credential

    profile = tmp_path / "profiles" / "general"
    profile.mkdir(parents=True)
    seed_profile_credential(tmp_path, "general", "deepseek", {"DEEPSEEK_API_KEY": "unit-test-secret-value"})
    target = profile / ".env"
    assert target.stat().st_mode & 0o777 == 0o600
    assert "DEEPSEEK_API_KEY=unit-test-secret-value" in target.read_text(encoding="utf-8")
    seed_profile_credential(tmp_path, "general", "openrouter", {"OPENROUTER_API_KEY": "should-not-write"})
    assert "OPENROUTER" not in target.read_text(encoding="utf-8")


def test_health_does_not_call_an_unconfigured_or_unverified_provider():
    report = {item["provider"]: item for item in check_providers({})}
    assert report["deepseek"]["called"] is False
    assert report["openrouter"]["called"] is False
    assert report["fal"]["called"] is False


def test_stream_json_keeps_the_final_text_and_tool_name(tmp_path: Path):
    class Result:
        returncode = 0
        stdout = "\n".join(
            [
                json.dumps({"type": "text", "text": "po"}),
                json.dumps({"type": "tool_use", "name": "todo"}),
                json.dumps({"type": "result", "text": "pong"}),
            ]
        )
        stderr = "session_id: stream1\n"

    turn = run_turn(
        _decision(),
        "say pong",
        profile="general",
        home=tmp_path,
        runner=lambda argv, env: Result(),
        install_profile=False,
        hermes_bin="hermes",
        output_format="stream-json",
    )
    assert "--format" in turn.argv
    assert turn.response == "pong"
    assert turn.tool_names == ("todo",)
    assert turn.session_id == "stream1"


def test_unselected_decision_is_not_launched(tmp_path: Path):
    decision = _decision(status="unconfigured", provider="", model="", reason="missing", base_url="")
    with pytest.raises(SessionError):
        build_argv(decision, profile="general", query_file=tmp_path / "q.txt")
