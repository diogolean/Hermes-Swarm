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
    create_missing_topics,
    discover_forum_chat_id,
    discover_group_chat_id,
    harvest_created_topics,
    credential_env,
    hermes_env,
    install_routes,
    merge_env,
    parse_user_ids,
    profile_routes,
    sync_topic_ids,
    telegram_method,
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
    partial = credential_env("token-value", users)
    assert "TELEGRAM_GROUP_ALLOWED_CHATS" not in partial
    assert partial["GATEWAY_ALLOW_ALL_USERS"] == "false"
    merged = merge_env("OTHER=1\nTELEGRAM_BOT_TOKEN=old\n", env)
    assert "TELEGRAM_BOT_TOKEN=token-value" in merged
    assert "OTHER=1" in merged
    assert merged.count("TELEGRAM_BOT_TOKEN=") == 1
    routes = profile_routes("-100200", {"developer": "10", "research": "11", "automation": "12", "media": "13", "UI Reverse": "14"}, users)
    general = next(route for route in routes if route["name"] == "general")
    assert general["thread_id"] == "1"
    assert general["profile"] == "general"
    assert any(route["name"] == "dm-42" and route["profile"] == "general" for route in routes)
    assert topics_to_create({"Developer"}) == ("Research", "Automation", "Media", "UI Reverse")


def test_topic_sync_is_idempotent_and_hides_transport_errors():
    current, missing = sync_topic_ids({}, is_forum=True)
    assert current["HERDZ"] == "1"
    assert "General" not in current
    assert "Cadu" not in missing
    assert "HERDZ" not in missing
    assert "General" not in missing
    created: list[str] = []

    def create(name: str) -> str:
        created.append(name)
        return {"Developer": "10", "Research": "11", "Automation": "12", "Media": "13", "UI Reverse": "14"}[name]

    once = create_missing_topics(current, missing, create)
    again, missing_again = sync_topic_ids(once, is_forum=True)
    assert missing_again == ()
    assert create_missing_topics(again, missing_again, create) == again
    assert created == ["Developer", "Research", "Automation", "Media", "UI Reverse"]
    payload = {
        "result": [
            {"my_chat_member": {"chat": {"id": -100777, "type": "supergroup", "is_forum": True}}},
            {"message": {"message_thread_id": 10, "forum_topic_created": {"name": "Developer"}, "chat": {"id": -100777, "type": "supergroup"}}},
        ]
    }
    assert discover_group_chat_id(payload) == "-100777"
    assert harvest_created_topics(payload)["Developer"] == "10"
    text = "gateway:\n  multiplex_profiles: true\n  profile_routes: []\n  strict: false\n"
    routes = profile_routes("-100777", once, ("42",))
    rendered = install_routes(text, routes)
    assert rendered.count("profile_routes:") == 1
    assert install_routes(rendered, routes) == rendered
    assert '"1"' in rendered

    def opener(request, timeout):
        raise OSError("https://api.telegram.org/bot999:ABCDEFGHIJKLMNOP/getMe")

    with pytest.raises(TelegramPlanError) as caught:
        telegram_method("999:ABCDEFGHIJKLMNOP", "getMe", opener=opener)
    assert "ABCDEF" not in str(caught.value)
    assert "getMe" in str(caught.value)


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
    script = (repo_root() / "deploy" / "oracle" / "enable-tailscale.sh").read_text(encoding="utf-8")
    assert "tailscale serve --bg --yes" in script
    assert "funnel" not in script
    watcher = (repo_root() / "deploy" / "oracle" / "watch-telegram-topics.sh").read_text(encoding="utf-8")
    assert "api.telegram.org" in watcher
    assert "createForumTopic" not in watcher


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
