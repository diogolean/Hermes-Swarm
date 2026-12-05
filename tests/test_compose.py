"""Compose files stay loopback-bound and free of privileged settings."""

from __future__ import annotations

from pathlib import Path

import yaml

from master_hermes.paths import repo_root


def _load(name: str) -> dict:
    return yaml.safe_load((repo_root() / name).read_text(encoding="utf-8"))


def test_main_compose_pins_the_official_image_and_loopback_ports():
    compose = _load("docker-compose.yml")
    text = (repo_root() / "docker-compose.yml").read_text(encoding="utf-8")
    assert "docker.sock" not in text
    assert "privileged" not in text
    assert "network_mode" not in text
    gateway = compose["services"]["gateway"]
    dashboard = compose["services"]["dashboard"]
    assert gateway["image"].startswith("nousresearch/hermes-agent@sha256:")
    assert dashboard["image"] == gateway["image"]
    assert gateway["restart"] == "unless-stopped"
    assert str(gateway["ports"][0]).startswith("127.0.0.1:")
    assert str(dashboard["ports"][0]).startswith("127.0.0.1:")
    assert gateway["volumes"] == ["hermes-data:/opt/data"]
    assert "healthcheck" in gateway
    assert compose["volumes"]["hermes-data"] is None or compose["volumes"]["hermes-data"] == {}


def test_edge_compose_is_opt_in_and_loopback():
    compose = _load("docker-compose.edge.yml")
    caddy = compose["services"]["caddy"]
    assert caddy["profiles"] == ["edge"]
    assert caddy["image"].startswith("caddy@sha256:")
    assert all(str(port).startswith("127.0.0.1:") for port in caddy["ports"])
    caddyfile = (repo_root() / "docker" / "Caddyfile").read_text(encoding="utf-8")
    assert "reverse_proxy dashboard:9119" in caddyfile


def test_runtime_pin_matches_compose_digest():
    pin = (repo_root() / "runtime" / "PIN").read_text(encoding="utf-8")
    compose = (repo_root() / "docker-compose.yml").read_text(encoding="utf-8")
    digest = "sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
    assert digest in pin
    assert digest in compose
    assert Path(repo_root() / "runtime" / "providers.json").is_file()
