"""Repair inbox freshness guards reject stale apply requests."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from hermes_swarm.repair import file_sha256, inbox_request, process_inbox


def _setup(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    root = tmp_path / "deploy"
    home = tmp_path / "home"
    target = root / "src" / "hermes_swarm" / "bot_ui.py"
    target.parent.mkdir(parents=True)
    target.write_text("print('fresh')\n", encoding="utf-8")
    (home / "swarm-bot" / "repair-inbox").mkdir(parents=True)
    monkeypatch.setenv("HERMES_SWARM_ROOT", str(root))
    monkeypatch.setenv("HERMES_SWARM_HOME", str(home))
    monkeypatch.setenv("HERDZ_BACKUP_ROOT", str(root / "backups"))
    monkeypatch.setenv("REPAIR_MAX_AGE_SECONDS", "900")
    return home, target


def _write_request(home: Path, payload: dict) -> Path:
    path = home / "swarm-bot" / "repair-inbox" / f"{int(time.time() * 1000)}.json"
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return path


def test_inbox_request_records_expected_sha256(tmp_path: Path, monkeypatch):
    home, target = _setup(tmp_path, monkeypatch)
    path = inbox_request(home, {"op": "apply", "path": str(target), "text": "print('old')\n"})
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["expected_sha256"] == file_sha256(target)
    assert payload["created_at"]


def test_stale_sha256_is_rejected_without_touching_target(tmp_path: Path, monkeypatch):
    home, target = _setup(tmp_path, monkeypatch)
    original = target.read_text(encoding="utf-8")
    request = _write_request(
        home,
        {
            "op": "apply",
            "path": str(target),
            "text": "print('stale copy')\n",
            "expected_sha256": "0" * 64,
            "created_at": time.time() + 5,
        },
    )
    results = process_inbox(home, root=tmp_path / "deploy")
    assert results[0]["reason"] == "stale_sha256"
    assert target.read_text(encoding="utf-8") == original
    assert not request.exists()
    assert list((home / "swarm-bot" / "repair-inbox" / "rejected").glob("*.json"))


def test_target_newer_than_request_is_rejected(tmp_path: Path, monkeypatch):
    home, target = _setup(tmp_path, monkeypatch)
    request = _write_request(
        home,
        {
            "op": "apply",
            "path": str(target),
            "text": "print('old deploy')\n",
            "created_at": time.time() - 10,
        },
    )
    time.sleep(0.05)
    target.write_text("print('newer deploy')\n", encoding="utf-8")
    os.utime(target, None)
    results = process_inbox(home, root=tmp_path / "deploy")
    assert results[0]["reason"] == "target_newer_than_request"
    assert target.read_text(encoding="utf-8") == "print('newer deploy')\n"
    assert not request.exists()
    rejected = home / "swarm-bot" / "repair-inbox" / "rejected"
    assert rejected.is_dir()
    assert list(rejected.glob("*.json"))


def test_expired_request_is_rejected(tmp_path: Path, monkeypatch):
    home, target = _setup(tmp_path, monkeypatch)
    original = target.read_text(encoding="utf-8")
    request = _write_request(
        home,
        {
            "op": "apply",
            "path": str(target),
            "text": "print('expired')\n",
            "created_at": time.time() - 1200,
        },
    )
    results = process_inbox(home, root=tmp_path / "deploy")
    assert results[0]["reason"] == "expired_request"
    assert target.read_text(encoding="utf-8") == original
    assert not request.exists()
    assert (home / "swarm-bot" / "repair-inbox" / "rejected").is_dir()
