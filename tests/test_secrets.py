"""Secret names, environment boundaries, and redaction. No real credentials."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hermes_swarm.paths import repo_root
from hermes_swarm.redact import redact
from hermes_swarm.secrets import (
    MissingSecretError,
    SecretBoundaryError,
    SecretError,
    configured_secret_values,
    evaluate,
    load_inventory,
    parse_env_file,
    render_env_example,
    vault_names,
)


def _plant(label: str) -> str:
    return label + "-" + ("k" * 24)


def test_inventory_has_names_and_no_values():
    text = (repo_root() / "secrets" / "inventory.yaml").read_text(encoding="utf-8")
    assert "value:" not in text
    variables = load_inventory()
    names = {item.name for item in variables}
    assert "API_SERVER_KEY" in names
    assert "OCI_VAULT_ID" in names
    assert "staging-API_SERVER_KEY" in text
    assert "production-API_SERVER_KEY" in text
    for item in variables:
        assert item.kind in {"config", "secret", "identifier"}
        assert item.purpose


def test_env_example_covers_the_inventory_and_has_empty_secrets():
    example = (repo_root() / ".env.example").read_text(encoding="utf-8")
    assert example == render_env_example()
    for variable in load_inventory():
        assert f"{variable.name}=" in example
    assert "OPENROUTER_API_KEY=" in example
    assert "sk-" not in example


def test_development_does_not_require_credentials():
    report = evaluate({}, env_file=Path("/no/such/hermes-swarm.env"))
    assert report.environment == "development"
    assert report.runtime == "local"
    assert "API_SERVER_KEY" in report.unset_optional


def test_enabled_api_names_the_missing_key(tmp_path: Path):
    env_file = tmp_path / "dev.env"
    env_file.write_text("API_SERVER_ENABLED=true\nAPI_SERVER_KEY=\n", encoding="utf-8")
    with pytest.raises(MissingSecretError) as caught:
        evaluate({"HERMES_SWARM_ENV": "development"}, env_file=env_file)
    message = str(caught.value)
    assert "API_SERVER_KEY" in message
    assert "development" in message
    assert "gitignored .env" in message


def test_cursor_cloud_refuses_production_secrets():
    planted = _plant("prod")
    with pytest.raises(SecretBoundaryError) as caught:
        evaluate(
            {
                "CURSOR_AGENT": "1",
                "HERMES_SWARM_ENV": "production",
                "HERMES_SWARM_RUNTIME": "oracle",
                "API_SERVER_KEY": planted,
            },
            env_file=Path("/no/such/hermes-swarm.env"),
        )
    message = str(caught.value)
    assert "Cursor Cloud" in message
    assert planted not in message


def test_custom_provider_names_the_missing_endpoint_and_key():
    with pytest.raises(SecretError) as caught:
        evaluate(
            {"ECONOMY_PROVIDER": "custom", "HERMES_SWARM_RUNTIME": "local"},
            env_file=Path("/no/such/hermes-swarm.env"),
        )
    message = str(caught.value)
    assert "OPENAI_COMPATIBLE_API_KEY" in message
    assert "OPENAI_COMPATIBLE_BASE_URL" in message


def test_selected_provider_names_its_credential():
    with pytest.raises(MissingSecretError) as caught:
        evaluate(
            {"ECONOMY_PROVIDER": "openrouter", "HERMES_SWARM_RUNTIME": "cursor-cloud"},
            env_file=Path("/no/such/hermes-swarm.env"),
        )
    message = str(caught.value)
    assert "OPENROUTER_API_KEY" in message
    assert "Cursor Environment Secret" in message


def test_configured_report_keeps_the_value_out_of_the_result():
    planted = _plant("dev")
    report = evaluate(
        {"ECONOMY_PROVIDER": "openrouter", "OPENROUTER_API_KEY": planted},
        env_file=Path("/no/such/hermes-swarm.env"),
    )
    assert "OPENROUTER_API_KEY" in report.configured
    assert planted not in repr(report)


def test_production_requires_vault_identifiers_not_development_keys():
    with pytest.raises(SecretError) as caught:
        evaluate(
            {"HERMES_SWARM_ENV": "production", "HERMES_SWARM_RUNTIME": "oracle"},
            env_file=Path("/no/such/hermes-swarm.env"),
        )
    message = str(caught.value)
    assert "OCI_VAULT_ID" in message
    assert "OCI_COMPARTMENT_ID" in message


def test_process_environment_wins_over_an_empty_file(tmp_path: Path):
    planted = _plant("local")
    env_file = tmp_path / "dev.env"
    env_file.write_text("OPENROUTER_API_KEY=\n", encoding="utf-8")
    report = evaluate(
        {"ECONOMY_PROVIDER": "openrouter", "OPENROUTER_API_KEY": planted},
        env_file=env_file,
    )
    assert "OPENROUTER_API_KEY" in report.configured
    assert planted not in repr(report)


def test_broken_env_line_is_not_echoed():
    planted = _plant("leak")
    with pytest.raises(SecretError) as caught:
        parse_env_file(f"NOT A VALID LINE {planted}")
    assert planted not in str(caught.value)


def test_redaction_removes_a_configured_secret(monkeypatch: pytest.MonkeyPatch):
    planted = "sk-" + ("e" * 24)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", planted)
    cleaned = redact(f"request failed using {planted}", extra=configured_secret_values())
    assert planted not in cleaned
    assert "[redacted]" in cleaned


def test_vault_names_are_the_control_plane_list():
    names = vault_names()
    assert "API_SERVER_KEY" in names
    assert "OPENROUTER_API_KEY" not in names


def test_inventory_file_is_not_ignored():
    completed = subprocess.run(
        ["git", "check-ignore", "-q", "secrets/inventory.yaml"],
        cwd=repo_root(),
        check=False,
    )
    assert completed.returncode == 1


def test_fetch_script_refuses_cursor_cloud_before_oci():
    script = repo_root() / "deploy" / "oracle" / "fetch-secrets.sh"
    completed = subprocess.run(
        ["bash", str(script)],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "CURSOR_AGENT": "1",
            "HERMES_SWARM_ALLOW_SECRET_FETCH": "1",
            "HERMES_SWARM_ENV": "production",
        },
    )
    assert completed.returncode == 2
    assert "Cursor Cloud" in completed.stdout
    assert "fetched" not in completed.stdout


def test_fetch_script_refuses_without_an_environment():
    script = repo_root() / "deploy" / "oracle" / "fetch-secrets.sh"
    completed = subprocess.run(
        ["bash", str(script)],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HERMES_SWARM_ALLOW_SECRET_FETCH": "1"},
    )
    assert completed.returncode == 2
    assert "staging or production" in completed.stdout
    text = script.read_text(encoding="utf-8")
    assert "instance_principal" in text
    assert 'echo "$value"' not in text
    assert 'echo "${value}"' not in text
    assert "${environment}-${name}" in text
