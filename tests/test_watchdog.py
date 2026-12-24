"""Host watchdog stays deterministic and skips the captain profile."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from hermes_swarm.health_status import load_status
from hermes_swarm.watchdog import check_profile_yaml, run_watchdog, should_invoke_fixer


def _runner_ok(argv: list[str]) -> subprocess.CompletedProcess[str]:
    if argv[:2] == ["docker", "ps"]:
        return subprocess.CompletedProcess(argv, 0, "hermes-swarm-gateway-1\tUp 2 hours (healthy)\n", "")
    if argv[:2] == ["systemctl", "is-active"]:
        return subprocess.CompletedProcess(argv, 0, "active\n", "")
    return subprocess.CompletedProcess(argv, 1, "", "unexpected")


def test_yaml_check_skips_captain_first_mate(tmp_path: Path):
    (tmp_path / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    captain = tmp_path / "profiles" / "captain-first-mate"
    captain.mkdir(parents=True)
    (captain / "config.yaml").write_text(":\n  - broken\n", encoding="utf-8")
    developer = tmp_path / "profiles" / "developer"
    developer.mkdir(parents=True)
    (developer / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    assert check_profile_yaml(tmp_path) == []
    (developer / "config.yaml").write_text(":\n  - broken\n", encoding="utf-8")
    issues = check_profile_yaml(tmp_path)
    assert issues and issues[0]["id"] == "yaml:developer"


def test_healthy_watchdog_does_not_invoke_fixer(tmp_path: Path):
    (tmp_path / "config.yaml").write_text("ok: true\n", encoding="utf-8")
    (tmp_path / "state").mkdir()
    heartbeat = tmp_path / "state" / "gateway.heartbeat"
    heartbeat.write_text("ok\n", encoding="utf-8")
    called = {"n": 0}

    def fixer(health):
        called["n"] += 1
        return {"asked": True}

    result = run_watchdog(tmp_path, runner=_runner_ok, invoke_fixer=fixer)
    assert result["status"]["status"] == "healthy"
    assert result["invoked"] is False
    assert called["n"] == 0
    assert (tmp_path / "swarm-bot" / "health-status.json").is_file()


def test_unchanged_fingerprint_skips_fixer_during_cooldown(tmp_path: Path):
    previous = {
        "status": "failing",
        "fingerprint": "abc",
        "handled_fingerprint": "abc",
        "handled_at": 1000,
    }
    current = {"status": "failing", "fingerprint": "abc"}
    assert should_invoke_fixer(previous, current, now=1100) is False
    assert should_invoke_fixer(previous, current, now=2000) is True
    assert should_invoke_fixer(previous, {"status": "healthy", "fingerprint": "zzz"}, now=1100) is False


def test_failing_watchdog_invokes_fixer_once(tmp_path: Path):
    (tmp_path / "config.yaml").write_text("ok: true\n", encoding="utf-8")
    seen: list[dict] = []

    def fixer(health):
        seen.append(health)
        return {"asked": False}

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 3, "inactive\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "")

    first = run_watchdog(tmp_path, runner=runner, invoke_fixer=fixer, now=50)
    assert first["invoked"] is True
    assert seen and "raw log" not in json.dumps(seen[0]).lower()
    second = run_watchdog(tmp_path, runner=runner, invoke_fixer=fixer, now=80)
    assert second["invoked"] is False
    assert load_status(tmp_path)["status"] == "failing"
