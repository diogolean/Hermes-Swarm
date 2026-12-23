"""Secret files are created at 0600 and loose copies are tightened without logging the secret."""

import logging
import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from hermes_swarm.connections import Catalog, ConnectionError
from hermes_swarm.mcp_tokens import TokenStore as HubTokens
from hermes_swarm.model_catalog import save_provider_key
from hermes_swarm.oauth_dcr import TokenStore
from hermes_swarm.secret_files import write_secret_text


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_token_store_key_and_bin_are_created_at_0600_under_umask_022(tmp_path: Path):
    previous = os.umask(0o022)
    try:
        store = TokenStore(tmp_path / "secrets" / "connection-tokens.bin")
        store.put("gmail", {"access_token": "sekret-value"})
    finally:
        os.umask(previous)
    key = tmp_path / "secrets" / "connection-tokens.key"
    blob = tmp_path / "secrets" / "connection-tokens.bin"
    assert _mode(key) == 0o600
    assert _mode(blob) == 0o600
    assert _mode(tmp_path / "secrets") == 0o700
    assert b"sekret-value" not in blob.read_bytes()


def test_existing_world_readable_key_is_tightened_without_logging_it(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    key = Fernet.generate_key()
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    key_path = secrets / "connection-tokens.key"
    key_path.write_bytes(key + b"\n")
    key_path.chmod(0o644)
    blob = secrets / "connection-tokens.bin"
    blob.write_bytes(b"not-a-token-blob")
    blob.chmod(0o644)
    store = TokenStore(blob, key_path)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ConnectionError):
            store.get("gmail")
    assert _mode(key_path) == 0o600
    assert _mode(blob) == 0o600
    logged = caplog.text
    assert "0600" in logged
    assert str(key_path) in logged
    assert key.decode() not in logged
    assert "not-a-token-blob" not in logged
    assert key_path.read_bytes().strip() == key


def test_exclusive_create_does_not_replace_an_existing_key(tmp_path: Path):
    key = Fernet.generate_key()
    key_path = tmp_path / "connection-tokens.key"
    key_path.write_bytes(key + b"\n")
    TokenStore(tmp_path / "connection-tokens.bin", key_path)
    assert key_path.read_bytes().strip() == key


def test_mcp_tokens_connections_and_provider_key_stay_private(tmp_path: Path):
    previous = os.umask(0o022)
    try:
        hub = HubTokens(tmp_path / "swarm-bot" / "mcp-tokens.json")
        hub.create("panel", "full")
        catalog = Catalog(tmp_path / "swarm-bot" / "connections.json")
        catalog.add_preset("gmail")
        save_provider_key(tmp_path, "deepseek", "deepseek-test-key-value")
        write_secret_text(tmp_path / "secrets" / "herdz-ask-token", "herdz-ask-secret-value\n")
    finally:
        os.umask(previous)
    assert _mode(tmp_path / "swarm-bot" / "mcp-tokens.json") == 0o600
    assert _mode(tmp_path / "swarm-bot" / "connections.json") == 0o600
    assert _mode(tmp_path / "swarm-bot" / "approvals.json") == 0o600
    assert _mode(tmp_path / "secrets" / "deepseek-api-key") == 0o600
    assert _mode(tmp_path / "secrets" / "herdz-ask-token") == 0o600
    assert "herdz-ask-secret-value" not in (tmp_path / "swarm-bot" / "mcp-tokens.json").read_text(encoding="utf-8")
