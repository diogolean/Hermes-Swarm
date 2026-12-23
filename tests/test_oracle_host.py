"""Host bootstrap and VM compose checks. Nothing here contacts OCI."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

from hermes_swarm.paths import repo_root


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo_root() / script)],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_bootstrap_refuses_cursor_cloud_and_ci():
    script = "deploy/oracle/bootstrap-ubuntu.sh"
    completed = _run(
        script,
        {
            "PATH": os.environ["PATH"],
            "CURSOR_AGENT": "1",
            "HERMES_SWARM_ALLOW_BOOTSTRAP": "1",
        },
    )
    assert completed.returncode == 2
    assert "Cursor Cloud" in completed.stdout
    text = (repo_root() / script).read_text(encoding="utf-8")
    for needle in (
        "PasswordAuthentication no",
        "PermitRootLogin no",
        "AllowUsers ${allow_users}",
        "SUDO_USER:-ubuntu",
        "fail2ban",
        "ufw allow 22/tcp",
        'HERMES_SWARM_PRIVATE_CIDR:-10.0.0.0/24',
        'ufw allow from "${private_cidr}"',
        "docker-compose-v2",
        "/srv/hermes",
        "SystemMaxUse=200M",
        "max-size",
        "10.0.0.30",
        "PRIVATE KEY",
    ):
        assert needle in text
    assert "BEGIN OPENSSH PRIVATE KEY" not in text
    syntax = subprocess.run(["bash", "-n", str(repo_root() / script)], check=False)
    assert syntax.returncode == 0


def test_bootstrap_refuses_without_the_opt_in():
    completed = _run(
        "deploy/oracle/bootstrap-ubuntu.sh",
        {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")},
    )
    assert completed.returncode == 2
    assert "HERMES_SWARM_ALLOW_BOOTSTRAP" in completed.stdout


def test_oracle_compose_is_loopback_and_uses_the_host_directory():
    path = repo_root() / "deploy" / "oracle" / "docker-compose.yml"
    text = path.read_text(encoding="utf-8")
    compose = yaml.safe_load(text)
    gateway = compose["services"]["gateway"]
    dashboard = compose["services"]["dashboard"]
    digest = "sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
    assert digest in (repo_root() / "runtime" / "PIN").read_text(encoding="utf-8")
    assert digest in (repo_root() / "docker-compose.yml").read_text(encoding="utf-8")
    assert gateway["image"] == dashboard["image"]
    assert digest in gateway["image"]
    assert gateway["volumes"] == ["/srv/hermes:/opt/data"]
    assert dashboard["volumes"] == ["/srv/hermes:/opt/data"]
    assert gateway["restart"] == "unless-stopped"
    assert all(str(port).startswith("127.0.0.1:") for port in gateway["ports"] + dashboard["ports"])
    assert dashboard["environment"]["GATEWAY_HEALTH_URL"] == "http://gateway:8642/health"
    assert gateway["environment"]["API_SERVER_HOST"] == "0.0.0.0"
    assert "docker.sock" not in text
    assert "privileged" not in text
    assert "DEEPSEEK_API_KEY=" not in text
    assert "sk-" not in text
    assert Path(repo_root() / "docs" / "oci-vm.md").is_file()


def test_validate_script_passes_without_reading_secrets(tmp_path: Path):
    skipped = _run(
        "deploy/oracle/validate.sh",
        {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")},
    )
    assert skipped.returncode == 0, skipped.stderr
    assert "ok compose" in skipped.stdout
    assert "version check skipped" in skipped.stdout
    assert "validate passed" in skipped.stdout

    hermes = tmp_path / "hermes"
    hermes.write_text("#!/bin/sh\necho 'Hermes Agent v0.23.6 (test)'\n", encoding="utf-8")
    hermes.chmod(0o755)
    completed = _run(
        "deploy/oracle/validate.sh",
        {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")},
    )
    assert completed.returncode == 0, completed.stderr
    assert "ok compose" in completed.stdout
    assert "ok hermes Hermes Agent v0.23.6 (test)" in completed.stdout
    assert "validate passed" in completed.stdout
    assert "sk-" not in completed.stdout
    assert "DEEPSEEK_API_KEY=" not in completed.stdout
