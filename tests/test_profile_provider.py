"""Installed profiles inherit deepseek-flash and a key that never lands in config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_swarm.profile_provider import (
    ProfileProviderError,
    apply_installed_profiles,
    ensure_model_text,
    ensure_profile_gateway_key,
    ensure_profile_provider,
    probe_profile,
    read_env_value,
    resolve_gateway_api_key,
)


def _profile(tmp_path: Path, name: str) -> None:
    folder = tmp_path / "profiles" / name
    folder.mkdir(parents=True)
    (folder / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")


def test_provider_block_is_idempotent_and_keeps_the_key_out_of_config(tmp_path: Path):
    _profile(tmp_path, "automation")
    phrase = "phrase-for-profile-env"
    ensure_profile_provider(tmp_path, "automation", phrase)
    ensure_profile_provider(tmp_path, "automation", phrase)
    config = (tmp_path / "profiles" / "automation" / "config.yaml").read_text(encoding="utf-8")
    assert config.count("provider: deepseek") == 1
    assert "default: deepseek-flash" in config
    assert phrase not in config
    assert "memory_enabled: true" in config
    assert read_env_value(tmp_path / "profiles" / "automation" / ".env", "DEEPSEEK_API_KEY") == phrase
    assert oct((tmp_path / "profiles" / "automation" / ".env").stat().st_mode & 0o777) == "0o600"


def test_apply_covers_every_installed_profile(tmp_path: Path):
    for name in ("general", "media"):
        _profile(tmp_path, name)
    names = apply_installed_profiles(tmp_path, "another-phrase")
    assert names == ["general", "media"]


def test_probe_fails_closed_without_printing_the_key(tmp_path: Path):
    _profile(tmp_path, "research")
    phrase = "research-phrase-value"
    ensure_profile_provider(tmp_path, "research", phrase)

    class _Body:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    seen = {}

    def opener(request, timeout=30):
        del timeout
        seen["auth"] = request.get_header("Authorization")
        return _Body()

    result = probe_profile(tmp_path / "profiles" / "research", opener=opener)
    assert result["reply"] == "pong"
    assert seen["auth"] == "Bearer " + phrase

    def broken(request, timeout=30):
        del request, timeout
        raise RuntimeError("failed " + phrase)

    with pytest.raises(ProfileProviderError) as caught:
        probe_profile(tmp_path / "profiles" / "research", opener=broken)
    assert phrase not in str(caught.value)


def test_home_env_wins_the_gateway_key(tmp_path: Path):
    phrase = "home-gateway-key"
    other = "file-gateway-key"
    (tmp_path / ".env").write_text("API_SERVER_KEY=" + phrase + "\n", encoding="utf-8")
    key_file = tmp_path / "api-server-key"
    key_file.write_text(other + "\n", encoding="utf-8")
    assert resolve_gateway_api_key(tmp_path, key_file) == phrase
    _profile(tmp_path, "general")
    ensure_profile_gateway_key(tmp_path, "general", phrase)
    config = (tmp_path / "profiles" / "general" / "config.yaml").read_text(encoding="utf-8")
    env = (tmp_path / "profiles" / "general" / ".env").read_text(encoding="utf-8")
    assert phrase not in config
    assert phrase in env
    assert other not in env


def test_model_text_replaces_an_existing_block():
    first = ensure_model_text("memory:\n  memory_enabled: true\n")
    changed = first.replace("default: deepseek-flash", "default: something-else")
    restored = ensure_model_text(changed)
    assert "something-else" not in restored
    assert restored.count("default: deepseek-flash") == 1
    assert "memory_enabled: true" in restored
