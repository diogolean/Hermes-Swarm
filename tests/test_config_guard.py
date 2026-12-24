from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import yaml

from hermes_swarm.config_guard import (
    audit_all_profiles,
    load_or_repair_config,
    recent_repairs,
    safe_write_config,
    try_structural_repair,
)
from hermes_swarm.native_settings import _config


CORRUPT_RUNPOD_SAMPLE = """\
model:
  provider: deepseek
  default: deepseek-flash
memory:
  memory_enabled: true
agent:
  disabled_toolsets:
    - terminal
platform_toolsets:
  api_server:
    - runpod
    - file
mcp_servers: {}
# herdz-grant:drive: begin
  drive:
    command: python3
    args:
      - /opt/data/mcp/drive.py
    enabled: true
# herdz-grant:drive: end
# newer custom setting added after last backup
custom_flag: keep_me
"""


def test_reproduces_runpod_corruption_and_structurally_repairs_without_losing_newer_settings(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    prof = home / "profiles" / "runpod-expert"
    prof.mkdir(parents=True)
    cfg = prof / "config.yaml"

    # Older valid backup without custom_flag
    old_good_dir = prof / "backups" / "config"
    old_good_dir.mkdir(parents=True)
    (old_good_dir / "config.yaml.good.20261220-183520").write_text(
        "memory:\n  memory_enabled: false\nmcp_servers: {}\n",
        encoding="utf-8",
    )

    # Write the broken file (reproducing the exact sidebar 502 bug)
    cfg.write_text(CORRUPT_RUNPOD_SAMPLE, encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(cfg.read_text(encoding="utf-8"))

    # Reading via native_settings._config triggers automatic self-repair
    loaded = _config(prof)
    assert isinstance(loaded, dict)
    assert "drive" in loaded["mcp_servers"]
    assert loaded["custom_flag"] == "keep_me"  # Newer setting preserved!
    assert loaded["memory"]["memory_enabled"] is True

    # On-disk config.yaml is now valid YAML
    reparsed = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert reparsed["custom_flag"] == "keep_me"
    assert "drive" in reparsed["mcp_servers"]

    # Broken copy was preserved
    corrupt_files = list(old_good_dir.glob("config.yaml.corrupt.*"))
    assert len(corrupt_files) == 1
    assert "mcp_servers: {}" in corrupt_files[0].read_text(encoding="utf-8")

    # Repair event was recorded in config-repairs.jsonl
    events = recent_repairs(home, "runpod-expert", limit=5)
    assert len(events) == 1
    assert events[0]["action"] == "repaired_structure"
    assert events[0]["agent"] == "runpod-expert"


def test_unrepairable_yaml_restores_latest_valid_backup(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    prof = home / "profiles" / "media"
    bdir = prof / "backups" / "config"
    bdir.mkdir(parents=True)
    cfg = prof / "config.yaml"

    older = bdir / "config.yaml.good.20261219-100000"
    older.write_text("memory:\n  memory_enabled: false\n", encoding="utf-8")
    newer = bdir / "config.yaml.good.20261220-180000"
    newer.write_text("memory:\n  memory_enabled: true\nmcp_servers: {}\n", encoding="utf-8")
    os.utime(older, (time.time() - 100, time.time() - 100))
    os.utime(newer, (time.time() - 10, time.time() - 10))

    cfg.write_text("agent: [unclosed\n  broken: : :\n", encoding="utf-8")

    loaded, record = load_or_repair_config(home, "media", cfg)
    assert record is not None
    assert record["action"] == "restored_backup"
    assert "20261220-180000" in (record["restored_from"] or "")
    assert loaded["memory"]["memory_enabled"] is True
    assert list(bdir.glob("config.yaml.corrupt.*"))


def test_safe_write_config_rejects_invalid_yaml_and_deduplicates_backups(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    prof = home / "profiles" / "developer"
    prof.mkdir(parents=True)
    cfg = prof / "config.yaml"

    valid_v1 = "memory:\n  memory_enabled: true\nmcp_servers: {}\n"
    safe_write_config(home, "developer", cfg, valid_v1)
    good_files_1 = list((prof / "backups" / "config").glob("config.yaml.good.*"))
    assert len(good_files_1) == 1

    # Writing identical content does not create duplicate backups
    safe_write_config(home, "developer", cfg, valid_v1)
    good_files_2 = list((prof / "backups" / "config").glob("config.yaml.good.*"))
    assert len(good_files_2) == 1

    # Writing invalid YAML is refused and existing valid file stays intact
    with pytest.raises((yaml.YAMLError, ValueError)):
        safe_write_config(home, "developer", cfg, CORRUPT_RUNPOD_SAMPLE)
    assert cfg.read_text(encoding="utf-8") == valid_v1


def test_captain_profile_is_never_modified(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    cap = home / "profiles" / "captain-first-mate"
    cap.mkdir(parents=True)
    cfg = cap / "config.yaml"
    cfg.write_text("agent: [broken\n", encoding="utf-8")

    with pytest.raises(ValueError):
        safe_write_config(home, "captain-first-mate", cfg, "memory:\n  memory_enabled: true\n")

    repairs = audit_all_profiles(home)
    assert repairs == []
    assert cfg.read_text(encoding="utf-8") == "agent: [broken\n"


def test_structural_repair_returns_none_for_unrelated_syntax_error() -> None:
    assert try_structural_repair("agent: [unclosed\n") is None

