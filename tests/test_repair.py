"""Allowlisted repair helper: backup, validate, rollback, no automatic restart."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_swarm.health_status import load_status
from hermes_swarm.repair import RepairError, apply_text, dispatch, request_restart, resolve_allowed


def test_repair_rejects_captain_and_secret_paths(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERMES_SWARM_ROOT", str(tmp_path / "deploy"))
    monkeypatch.setenv("HERMES_SWARM_HOME", str(tmp_path / "home"))
    (tmp_path / "deploy" / "src").mkdir(parents=True)
    (tmp_path / "home" / "profiles" / "captain-first-mate").mkdir(parents=True)
    with pytest.raises(RepairError):
        resolve_allowed(tmp_path / "home" / "profiles" / "captain-first-mate" / "config.yaml")
    with pytest.raises(RepairError):
        resolve_allowed(tmp_path / "deploy" / "scripts" / "herdz-swarm-config.py")
    allowed = tmp_path / "deploy" / "src" / "ok.py"
    allowed.write_text("x = 1\n", encoding="utf-8")
    assert resolve_allowed(allowed) == allowed.resolve()


def test_invalid_yaml_rolls_back(tmp_path: Path, monkeypatch):
    root = tmp_path / "deploy"
    home = tmp_path / "home"
    target = root / "profiles" / "developer" / "config.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_SWARM_ROOT", str(root))
    monkeypatch.setenv("HERMES_SWARM_HOME", str(home))
    monkeypatch.setenv("HERDZ_BACKUP_ROOT", str(root / "backups"))
    with pytest.raises(RepairError):
        apply_text(target, ":\n  - broken\n", home=home, root=root)
    assert "memory_enabled" in target.read_text(encoding="utf-8")
    assert list((root / "backups").rglob("config.yaml"))


def test_restart_is_pending_and_held_during_runpod(tmp_path: Path):
    home = tmp_path / "home"
    swarm = home / "swarm-bot"
    swarm.mkdir(parents=True)
    (swarm / "runpod-activity.json").write_text(json.dumps({"pod": {"running": True}}) + "\n", encoding="utf-8")
    result = request_restart(home, "Need a gateway restart")
    assert result["restarted"] is False
    assert result["held"] is True
    status = load_status(home)
    assert status["pending_restart"] is True
    assert "RunPod" in status["pending_restart_reason"]


def test_dispatch_status_and_unknown_op(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERMES_SWARM_HOME", str(tmp_path))
    view = dispatch({"op": "status"}, home=tmp_path)
    assert view["ok"] is True
    with pytest.raises(RepairError):
        dispatch({"op": "reboot"}, home=tmp_path)
