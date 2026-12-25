"""Shipped profile distributions stay installable and free of model ids."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from hermes_swarm.paths import profiles_dir
from hermes_swarm.profiles import iter_profiles
from hermes_swarm.router.config import load_settings

# Names taken from the Hermes 0.23.6 toolset registry. A typo here fails the test.
KNOWN_TOOLSETS = {
    "web",
    "browser",
    "vision",
    "image_gen",
    "video",
    "video_gen",
    "tts",
    "terminal",
    "file",
    "memory",
    "skills",
    "todo",
    "clarify",
    "session_search",
    "delegation",
    "coding",
    "cronjob",
    "computer_use",
    "kanban",
    "code_execution",
    "civitai",
    "runpod",
}


def test_profiles_match_the_expected_set():
    profiles = iter_profiles()
    assert [profile.name for profile in profiles] == [
        "automation",
        "civitai-expert",
        "developer",
        "general",
        "media",
        "paid-media-expert",
        "research",
        "runpod-expert",
        "ui-reverse",
    ]
    assert next(profile.economy_bias for profile in profiles if profile.name == "media") == "specialist"


def test_profile_configs_do_not_pin_models_or_enable_mcp():
    for profile in iter_profiles():
        config = yaml.safe_load((profile.root / "config.yaml").read_text(encoding="utf-8"))
        assert "model" not in config
        assert config["mcp_servers"] == {}
        assert config["streaming"]["enabled"] is True
        assert config["approvals"]["mode"] == "manual"
        assert config["approvals"]["unattended_mode"] == "deny"
        assert config["memory"]["memory_enabled"] is True
        disabled = set(config["agent"]["disabled_toolsets"])
        enabled = set(config["platform_toolsets"]["cli"])
        assert disabled.isdisjoint(enabled)
        assert disabled | enabled <= KNOWN_TOOLSETS
        mcp = json.loads((profile.root / "mcp.json").read_text(encoding="utf-8"))
        assert mcp["mcpServers"] == {}
        assert list((profile.root / "skills").glob("*/SKILL.md"))


def test_developer_keeps_terminal_and_research_does_not():
    by_name = {profile.name: profile for profile in iter_profiles()}
    developer = yaml.safe_load((by_name["developer"].root / "config.yaml").read_text(encoding="utf-8"))
    research = yaml.safe_load((by_name["research"].root / "config.yaml").read_text(encoding="utf-8"))
    assert "terminal" not in developer["agent"]["disabled_toolsets"]
    assert "coding" in developer["platform_toolsets"]["cli"]
    assert developer["delegation"]["worktree_isolation"] is True
    assert "terminal" in research["agent"]["disabled_toolsets"]
    assert "file" in research["agent"]["disabled_toolsets"]


def test_render_writes_a_model_only_when_the_slot_is_configured(tmp_path: Path):
    from hermes_swarm.profiles import render_profiles

    empty = load_settings(
        {
            "ROUTING_MODE": "auto",
            "ECONOMY_PROVIDER": "",
            "ECONOMY_MODEL": "",
            "STRONG_PROVIDER": "",
            "STRONG_MODEL": "",
            "SPECIALIST_PROVIDER": "",
            "SPECIALIST_MODEL": "",
        }
    )
    rendered = render_profiles(empty, destination=tmp_path / "empty")
    general = yaml.safe_load((rendered / "general" / "config.yaml").read_text(encoding="utf-8"))
    assert "model" not in general

    filled = load_settings(
        {
            "ROUTING_MODE": "auto",
            "ECONOMY_PROVIDER": "openrouter",
            "ECONOMY_MODEL": "operator-economy",
            "STRONG_PROVIDER": "",
            "STRONG_MODEL": "",
            "SPECIALIST_PROVIDER": "custom",
            "SPECIALIST_MODEL": "operator-specialist",
            "OPENAI_COMPATIBLE_BASE_URL": "http://127.0.0.1:8000/v1",
        }
    )
    rendered = render_profiles(filled, destination=tmp_path / "filled")
    media = yaml.safe_load((rendered / "media" / "config.yaml").read_text(encoding="utf-8"))
    assert media["model"]["provider"] == "custom"
    assert media["model"]["default"] == "operator-specialist"
    assert media["model"]["base_url"] == "http://127.0.0.1:8000/v1"
    assert "api_key" not in media["model"]
    assert (profiles_dir() / "media" / "config.yaml").read_text(encoding="utf-8").find("operator-specialist") == -1
