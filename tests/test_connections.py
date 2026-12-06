"""Connection catalog, secret refusal, and the approval timeout."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hermes_swarm.connections import (
    SANDBOX_ROOT,
    Catalog,
    ConnectionError,
    needs_approval,
)


def _present(names: set[str]):
    return lambda name: name in names


def test_preset_stays_off_until_its_secret_exists(tmp_path: Path):
    catalog = Catalog(tmp_path / "connections.json", present=_present(set()))
    gmail = catalog.add_preset("gmail")
    assert gmail.public(catalog.present)["status"] == "needs_secret"
    assert "GOOGLE_OAUTH_CLIENT_ID" in gmail.public(catalog.present)["missing"]
    with pytest.raises(ConnectionError, match="GOOGLE_OAUTH_CLIENT_ID"):
        catalog.set_enabled("gmail", True)
    ready = Catalog(tmp_path / "ready.json", present=_present({"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"}))
    ready.add_preset("gmail")
    ready.set_enabled("gmail", True)
    assert ready.connections["gmail"].public(ready.present)["status"] == "saved"


def test_whatsapp_and_playwright_and_oci_stay_gated(tmp_path: Path):
    catalog = Catalog(tmp_path / "connections.json", present=_present(set()))
    catalog.add_preset("whatsapp")
    catalog.add_preset("playwright")
    catalog.add_preset("oci")
    with pytest.raises(ConnectionError):
        catalog.set_enabled("whatsapp", True)
    with pytest.raises(ConnectionError, match="Playwright"):
        catalog.set_enabled("playwright", True)
    with pytest.raises(ConnectionError, match="OCI"):
        catalog.set_enabled("oci", True)
    filesystem = catalog.add_preset("filesystem")
    assert SANDBOX_ROOT in filesystem.command
    catalog.set_enabled("filesystem", True)
    assert catalog.connections["filesystem"].enabled is True


def test_custom_entries_reject_secret_values_and_unpinned_commands(tmp_path: Path):
    catalog = Catalog(tmp_path / "connections.json")
    with pytest.raises(ConnectionError):
        catalog.add_custom({"kind": "remote", "title": "Hooks", "url": "https://hooks.example/api", "token": "super-secret-value"})
    with pytest.raises(ConnectionError):
        catalog.add_custom({"kind": "remote", "title": "Hooks", "url": "https://user:secret@hooks.example/api"})
    with pytest.raises(ConnectionError):
        catalog.add_custom({"kind": "stdio", "title": "Tools", "command": ["npx", "-y", "@scope/tool@latest"]})
    with pytest.raises(ConnectionError):
        catalog.add_custom({"kind": "stdio", "title": "Tools", "command": ["bash", "-c", "echo hi"]})
    added = catalog.add_custom(
        {
            "kind": "rest",
            "title": "Billing",
            "url": "https://billing.example/v1",
            "secrets": ["BILLING_TOKEN"],
        }
    )
    assert added.transport == "rest"
    assert added.secrets == ["BILLING_TOKEN"]
    text = (tmp_path / "connections.json").read_text(encoding="utf-8")
    assert "BILLING_TOKEN" in text
    assert "super-secret" not in text


def test_native_and_fallback_routes(tmp_path: Path):
    catalog = Catalog(tmp_path / "connections.json", present=_present(set()))
    github = catalog.add_preset("github")
    assert github.provider == "github"
    assert "GITHUB_PAT" in github.secrets
    with pytest.raises(ConnectionError, match="GITHUB_PAT"):
        catalog.set_enabled("github", True)
    telegram = catalog.add_preset("telegram-user")
    assert telegram.public(catalog.present)["status"] == "needs_secret"
    ready = Catalog(
        tmp_path / "telegram.json",
        present=_present({"TELEGRAM_API_ID", "TELEGRAM_API_HASH"}),
    )
    ready.add_preset("telegram-user")
    assert ready.connections["telegram-user"].public(ready.present)["status"] == "needs_login"
    logged = Catalog(
        tmp_path / "logged.json",
        present=_present({"TELEGRAM_API_ID", "TELEGRAM_API_HASH"}),
        session_ready=lambda ident: ident == "telegram-user",
    )
    logged.add_preset("telegram-user")
    logged.set_enabled("telegram-user", True)
    assert logged.connections["telegram-user"].public(logged.present, session_ready=True)["status"] == "saved"
    fallback = Catalog(tmp_path / "fallback.json", environment=lambda: "production")
    fallback.add_custom(
        {
            "kind": "remote",
            "title": "Other App",
            "url": "https://remote.mcp.pipedream.net/v3",
            "provider": "pipedream",
            "app_slug": "asana",
        }
    )
    with pytest.raises(ConnectionError, match="development"):
        fallback.set_enabled("other-app", True)
    assert catalog.add_preset("notion").provider == "dcr"
    assert catalog.add_preset("gmail").provider == "google"


def test_scope_and_approval_timeout_denies(tmp_path: Path):
    start = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
    catalog = Catalog(tmp_path / "connections.json", present=_present(set()))
    catalog.add_preset("filesystem")
    catalog.set_enabled("filesystem", True)
    catalog.set_agents("filesystem", ["developer"])
    assert catalog.authorize("developer", "filesystem", "list files", start) == "allowed"
    with pytest.raises(ConnectionError, match="not allowed"):
        catalog.authorize("general", "filesystem", "list files", start)
    approval = catalog.request_approval("filesystem", "developer", "delete report", start)
    with pytest.raises(ConnectionError, match="approval required"):
        catalog.authorize("developer", "filesystem", "delete report", start)
    catalog.decide(approval.id, "approve", start + timedelta(minutes=1))
    assert catalog.authorize("developer", "filesystem", "delete report", start + timedelta(minutes=1)) == "allowed"
    late = catalog.request_approval("filesystem", "developer", "send note", start)
    catalog.expire(start + timedelta(minutes=5))
    assert catalog.approvals[late.id].state == "denied"
    assert needs_approval("publish release") is True
    assert needs_approval("list files") is False
