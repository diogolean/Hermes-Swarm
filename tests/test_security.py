"""Repository secret rules and the local scanner."""

from __future__ import annotations

from pathlib import Path

from master_hermes.paths import repo_root
from master_hermes.secret_scan import scan


def test_checkout_has_no_credential_shaped_text():
    assert scan(repo_root()) == []


def test_scanner_flags_a_private_key(tmp_path: Path):
    sample = tmp_path / "notes.md"
    header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    sample.write_text(header + "\nabc\n", encoding="utf-8")
    assert scan(tmp_path)


def test_env_example_is_placeholders_only():
    text = (repo_root() / ".env.example").read_text(encoding="utf-8")
    assert "API_SERVER_KEY=" in text
    assert "sk-" not in text
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            assert value.strip() == ""


def test_gitignore_covers_secret_paths():
    text = (repo_root() / ".gitignore").read_text(encoding="utf-8")
    for needle in (".env", "*.pem", "var/", "secrets/*", "auth.json"):
        assert needle in text


def test_deploy_script_refuses_without_an_explicit_opt_in():
    script = (repo_root() / "deploy" / "oracle" / "deploy.sh").read_text(encoding="utf-8")
    assert 'MASTER_HERMES_ALLOW_DEPLOY:-}" != "1"' in script
    assert "GITHUB_ACTIONS" in script
