"""Phase 1 model, dashboard auth, Tailscale, and Telegram topic plan."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hermes_swarm.hermes_model import set_model_block
from hermes_swarm.paths import repo_root
from hermes_swarm.telegram_topics import (
    TelegramPlanError,
    discover_forum_chat_id,
    hermes_env,
    merge_env,
    parse_user_ids,
    profile_routes,
    topics_to_create,
)


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo_root() / script)],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_model_block_replaces_only_the_model_keys():
    source = "model:\n  provider: auto\n  default: anthropic/claude-opus-4.6\n  base_url: https://example.test\nmemory:\n  memory_enabled: true\n"
    updated = set_model_block(source, "deepseek", "deepseek-flash", "https://api.deepseek.com/v1")
    assert "provider: deepseek" in updated
    assert "default: deepseek-flash" in updated
    assert "base_url: https://api.deepseek.com/v1" in updated
    assert "memory_enabled: true" in updated


def test_model_block_rejects_injection():
    source = "model:\n  provider: auto\n  default: deepseek-flash\n"
    with pytest.raises(ValueError):
        set_model_block(source, "deepseek", "flash\npassword: x")


def test_telegram_allowlist_and_routes():
    users = parse_user_ids("42, 42, 7")
    assert users == ("42", "7")
    with pytest.raises(TelegramPlanError):
        parse_user_ids("")
    with pytest.raises(TelegramPlanError):
        parse_user_ids("*")
    env = hermes_env("token-value", users, "-100200")
    assert env["TELEGRAM_ALLOWED_USERS"] == "42,7"
    assert env["TELEGRAM_GROUP_ALLOWED_CHATS"] == "-100200"
    assert env["GATEWAY_ALLOW_ALL_USERS"] == "false"
    merged = merge_env("OTHER=1\nTELEGRAM_BOT_TOKEN=old\n", env)
    assert "TELEGRAM_BOT_TOKEN=token-value" in merged
    assert "OTHER=1" in merged
    assert merged.count("TELEGRAM_BOT_TOKEN=") == 1
    routes = profile_routes("-100200", {"developer": "10", "research": "11", "automation": "12", "media": "13"}, users)
    general = next(route for route in routes if route["name"] == "general")
    assert general["thread_id"] == "1"
    assert general["profile"] == "general"
    assert any(route["name"] == "dm-42" and route["profile"] == "general" for route in routes)
    assert topics_to_create({"Developer"}) == ("Research", "Automation", "Media")


def test_forum_discovery_returns_one_numeric_id():
    payload = {
        "result": [
            {"message": {"chat": {"id": -100555, "type": "supergroup", "is_forum": True}}},
            {"message": {"chat": {"id": 42, "type": "private"}}},
        ]
    }
    assert discover_forum_chat_id(payload) == "-100555"
    assert discover_forum_chat_id({"result": []}) is None


def test_dashboard_password_script_does_not_print_the_password(tmp_path: Path):
    phrase = "desk-login-not-for-logs"
    password = tmp_path / "password"
    password.write_text(phrase + "\n", encoding="utf-8")
    hermes = tmp_path / "hermes"
    hermes.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n", encoding="utf-8")
    hermes.chmod(0o755)
    completed = _run(
        "deploy/oracle/set-dashboard-password.sh",
        {
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "HERMES_SWARM_ALLOW_DASHBOARD_AUTH": "1",
            "HERMES_DASHBOARD_PASSWORD_FILE": str(password),
        },
    )
    assert completed.returncode == 0, completed.stderr
    assert phrase not in completed.stdout
    assert phrase not in completed.stderr
    assert "diogo" in completed.stdout


def test_tailscale_script_stays_quiet_without_a_key(tmp_path: Path):
    refused = _run(
        "deploy/oracle/enable-tailscale.sh",
        {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert refused.returncode == 2
    missing = _run(
        "deploy/oracle/enable-tailscale.sh",
        {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "HERMES_SWARM_ALLOW_TAILSCALE": "1",
            "TS_AUTHKEY_FILE": str(tmp_path / "missing"),
        },
    )
    assert missing.returncode == 0
    assert "TS_AUTHKEY is not on this host" in missing.stdout


def test_telegram_script_names_a_missing_token(tmp_path: Path):
    completed = _run(
        "deploy/oracle/apply-telegram.sh",
        {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "HERMES_SWARM_TELEGRAM_ENV": str(tmp_path / "missing.env"),
            "PYTHONPATH": str(repo_root() / "src"),
        },
    )
    assert completed.returncode == 0
    assert "TELEGRAM_BOT_TOKEN is not on this host" in completed.stdout


def test_oracle_compose_has_no_public_tunnel():
    text = (repo_root() / "deploy" / "oracle" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "cloudflared" not in text
    assert "CLOUDFLARE" not in text
    assert "privileged" not in text
    assert "127.0.0.1:" in text
