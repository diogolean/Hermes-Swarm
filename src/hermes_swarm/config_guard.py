"""Automatic validation, backup, and self-repair for Hermes profile config.yaml files.

Protects the HERDZ panel from HTTP 502 failures caused by invalid profile YAML:
- Refuses to write invalid YAML when writers use safe_write_config.
- Keeps deduplicated valid backups under <profile>/backups/config/config.yaml.good.*.
- On read (or periodic audit), if a non-captain profile config.yaml fails to parse:
  1. Preserves a copy of the broken file as config.yaml.corrupt.<timestamp>.
  2. Attempts a safe structural repair (for example, an empty mapping header like
     mcp_servers: {} followed by indented entries) so newer settings are kept.
  3. Falls back to restoring the newest valid backup if structural repair cannot fix it.
  4. Records every repair event in <home>/swarm-bot/config-repairs.jsonl.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import yaml

from hermes_swarm.hermes_skills import is_captain

_EMPTY_MAPPING_HEADER = re.compile(r"^([A-Za-z0-9_-]+):\s*\{\}\s*(#.*)?$")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_agent(agent_id: str) -> str:
    return "general" if agent_id in {"", "general", "default"} else agent_id


def infer_home_and_agent(path: Path) -> tuple[Path | None, str]:
    """Infer (hermes_home, agent_id) from a config.yaml path."""
    resolved = path.resolve()
    parent = resolved.parent
    if parent.parent.name == "profiles":
        return parent.parent.parent, parent.name
    return parent, "general"


def validate_yaml_mapping(text: str) -> dict[str, Any]:
    """Parse YAML text and require a mapping (or empty document)."""
    loaded = yaml.safe_load(text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("config.yaml root must be a YAML mapping")
    return loaded


def _owner_ids(path: Path) -> tuple[int | None, int | None]:
    target = path if path.exists() else path.parent
    try:
        st = target.stat()
        return st.st_uid, st.st_gid
    except OSError:
        return None, None


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    uid, gid = _owner_ids(path)
    if mode is None:
        if path.is_file():
            mode = (path.stat().st_mode & 0o777) or 0o600
        else:
            mode = 0o600
    body = text if (not text or text.endswith("\n")) else text + "\n"
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, mode)
    if uid is not None and gid is not None:
        try:
            os.chown(tmp, uid, gid)
        except OSError:
            pass
    os.replace(tmp, path)


def _backup_dir(path: Path) -> Path:
    folder = path.parent / "backups" / "config"
    if not folder.exists():
        folder.mkdir(parents=True, exist_ok=True)
        uid, gid = _owner_ids(path)
        if uid is not None and gid is not None:
            for d in (path.parent / "backups", folder):
                try:
                    os.chown(d, uid, gid)
                except OSError:
                    pass
    return folder


@contextlib.contextmanager
def _config_lock(home: Path | None, agent_id: str) -> Iterator[None]:
    if home is None:
        yield
        return
    lock_dir = home / "swarm-bot" / "config-locks"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{_safe_agent(agent_id)}.lock"
        handle = lock_path.open("a+")
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def save_valid_backup(
    home: Path | None,
    agent_id: str,
    path: Path,
    text: str | None = None,
) -> Path | None:
    """Save a deduplicated valid backup of config.yaml under <profile>/backups/config/."""
    if is_captain(agent_id):
        return None
    if text is None:
        if not path.is_file():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
    if not text.strip():
        return None
    try:
        parsed = validate_yaml_mapping(text)
    except (yaml.YAMLError, ValueError):
        return None
    if not parsed:
        return None

    normalized = text if text.endswith("\n") else text + "\n"
    folder = _backup_dir(path)
    existing = sorted(
        folder.glob("config.yaml.good.*"),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    if existing:
        try:
            if existing[0].read_text(encoding="utf-8") == normalized:
                return existing[0]
        except OSError:
            pass

    dest = folder / f"config.yaml.good.{_utc_stamp()}"
    if dest.exists():
        dest = folder / f"config.yaml.good.{_utc_stamp()}-{uuid.uuid4().hex[:4]}"
    _atomic_write(dest, normalized, mode=0o600)
    return dest


def safe_write_config(
    home: Path | None,
    agent_id: str,
    path: Path,
    text: str,
    *,
    mode: int | None = None,
) -> None:
    """Validate YAML before writing config.yaml and keep valid before/after backups."""
    if is_captain(agent_id):
        raise ValueError("captain profile config is protected")
    validate_yaml_mapping(text)
    normalized = text if (not text or text.endswith("\n")) else text + "\n"
    with _config_lock(home, agent_id):
        if path.is_file():
            save_valid_backup(home, agent_id, path)
        _atomic_write(path, normalized, mode=mode)
        save_valid_backup(home, agent_id, path, normalized)


def try_structural_repair(text: str) -> tuple[str, str] | None:
    """Attempt safe, lossless structural fixes for known YAML corruption patterns.

    Currently handles top-level <key>: {} headers (such as mcp_servers: {})
    followed by indented child entries (with optional blank or comment lines in between).
    """
    lines = text.splitlines()
    repaired = list(lines)
    changed_keys: list[str] = []

    for idx, line in enumerate(lines):
        match = _EMPTY_MAPPING_HEADER.match(line)
        if not match:
            continue
        nxt = idx + 1
        while nxt < len(lines) and (lines[nxt].strip() == "" or lines[nxt].lstrip().startswith("#")):
            nxt += 1
        if nxt < len(lines) and lines[nxt].startswith((" ", "\t")):
            key = match.group(1)
            comment = f" {match.group(2)}" if match.group(2) else ""
            repaired[idx] = f"{key}:{comment}"
            changed_keys.append(key)

    if not changed_keys:
        return None

    candidate = "\n".join(repaired).rstrip() + "\n"
    try:
        parsed = validate_yaml_mapping(candidate)
    except (yaml.YAMLError, ValueError):
        return None
    if not parsed:
        return None
    keys_str = ", ".join(changed_keys)
    return candidate, f"repaired empty mapping header ({keys_str}) before indented entries"


def find_latest_valid_backup(
    home: Path | None,
    agent_id: str,
    path: Path,
) -> Path | None:
    """Find the newest valid YAML backup for this profile."""
    candidates: list[Path] = []
    good_dir = path.parent / "backups" / "config"
    if good_dir.is_dir():
        candidates.extend(good_dir.glob("config.yaml.good.*"))
    if home is not None:
        sb_dir = home / "swarm-bot" / "config-backups" / _safe_agent(agent_id)
        if sb_dir.is_dir():
            candidates.extend(sb_dir.glob("*-config.yaml"))
    if path.parent.is_dir():
        candidates.extend(path.parent.glob("config.yaml.bak-*"))

    def _sort_key(p: Path) -> tuple[float, str]:
        try:
            return (p.stat().st_mtime, p.name)
        except OSError:
            return (0.0, p.name)

    for cand in sorted(candidates, key=_sort_key, reverse=True):
        if not cand.is_file():
            continue
        try:
            raw = cand.read_text(encoding="utf-8")
            parsed = validate_yaml_mapping(raw)
        except (OSError, yaml.YAMLError, ValueError):
            continue
        if parsed:
            return cand
    return None


def _repairs_log_path(home: Path) -> Path:
    return home / "swarm-bot" / "config-repairs.jsonl"


def _record_repair(home: Path | None, record: dict[str, Any]) -> None:
    print(
        f"[config_guard] agent={record.get('agent')} action={record.get('action')} "
        f"detail={record.get('detail')}",
        file=sys.stderr,
    )
    if home is None:
        return
    try:
        log_path = _repairs_log_path(home)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.chmod(log_path, 0o600)
    except OSError:
        pass


def recent_repairs(
    home: Path | None,
    agent_id: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return recent automatic config repair events (newest first)."""
    if home is None:
        return []
    log_path = _repairs_log_path(home)
    if not log_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if agent_id and item.get("agent") != _safe_agent(agent_id):
                continue
            rows.append(item)
    except OSError:
        return []
    return list(reversed(rows[-limit:]))


def load_or_repair_config(
    home: Path | None,
    agent_id: str,
    path: Path,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Load config.yaml as a dict; if invalid YAML, preserve corrupt copy and auto-repair."""
    if not path.is_file():
        return {}, None

    raw = path.read_text(encoding="utf-8")
    try:
        return validate_yaml_mapping(raw), None
    except (yaml.YAMLError, ValueError) as first_err:
        if is_captain(agent_id):
            raise
        err_text = str(first_err).splitlines()[0][:240]

    with _config_lock(home, agent_id):
        raw = path.read_text(encoding="utf-8")
        try:
            return validate_yaml_mapping(raw), None
        except (yaml.YAMLError, ValueError) as err:
            err_text = str(err).splitlines()[0][:240]

        stamp = _utc_stamp()
        corrupt_dir = _backup_dir(path)
        corrupt_copy = corrupt_dir / f"config.yaml.corrupt.{stamp}"
        if corrupt_copy.exists():
            corrupt_copy = corrupt_dir / f"config.yaml.corrupt.{stamp}-{uuid.uuid4().hex[:4]}"
        _atomic_write(corrupt_copy, raw, mode=0o600)

        # 1) Try safe structural repair first so newer settings are not lost.
        repaired = try_structural_repair(raw)
        if repaired is not None:
            repaired_text, reason = repaired
            parsed = validate_yaml_mapping(repaired_text)
            _atomic_write(path, repaired_text)
            good_copy = save_valid_backup(home, agent_id, path, repaired_text)
            record = {
                "timestamp": _iso_now(),
                "agent": _safe_agent(agent_id),
                "action": "repaired_structure",
                "detail": reason,
                "error": err_text,
                "corrupt_backup": str(corrupt_copy),
                "restored_from": None,
                "saved_backup": str(good_copy) if good_copy else None,
            }
            _record_repair(home, record)
            return parsed, record

        # 2) Fall back to restoring the newest valid backup.
        backup = find_latest_valid_backup(home, agent_id, path)
        if backup is not None:
            backup_text = backup.read_text(encoding="utf-8")
            parsed = validate_yaml_mapping(backup_text)
            _atomic_write(path, backup_text)
            record = {
                "timestamp": _iso_now(),
                "agent": _safe_agent(agent_id),
                "action": "restored_backup",
                "detail": f"restored latest valid backup ({backup.name})",
                "error": err_text,
                "corrupt_backup": str(corrupt_copy),
                "restored_from": str(backup),
                "saved_backup": None,
            }
            _record_repair(home, record)
            return parsed, record

        # 3) No repair or backup available: avoid crashing the panel with 502.
        record = {
            "timestamp": _iso_now(),
            "agent": _safe_agent(agent_id),
            "action": "repair_failed",
            "detail": "invalid YAML detected and no valid backup was available",
            "error": err_text,
            "corrupt_backup": str(corrupt_copy),
            "restored_from": None,
            "saved_backup": None,
        }
        _record_repair(home, record)
        return {}, record


def audit_all_profiles(home: Path) -> list[dict[str, Any]]:
    """Validate and auto-repair all non-captain profile configs, ensuring valid backups exist."""
    repairs: list[dict[str, Any]] = []
    targets: list[tuple[str, Path]] = []
    general_cfg = home / "config.yaml"
    if general_cfg.is_file():
        targets.append(("general", general_cfg))
    profiles_dir = home / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if is_captain(entry.name):
                continue
            cfg = entry / "config.yaml"
            if cfg.is_file():
                targets.append((entry.name, cfg))

    for agent_id, cfg in targets:
        try:
            parsed, record = load_or_repair_config(home, agent_id, cfg)
            if record is not None:
                repairs.append(record)
            elif parsed:
                save_valid_backup(home, agent_id, cfg)
        except Exception as exc:
            print(f"[config_guard] audit error for {agent_id}: {exc}", file=sys.stderr)
    return repairs

