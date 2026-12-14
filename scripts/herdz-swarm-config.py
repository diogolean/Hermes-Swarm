#!/usr/bin/env python3
"""Idempotent HERDZ swarm limits for a Hermes 0.23.6 home.

Not applied by this repository. Run it on the host when you want the limits:

    PYTHONPATH=src python3 scripts/herdz-swarm-config.py --home /srv/hermes

The script copies each file it changes to ``<name>.herdz-swarm.bak`` once,
then writes the new YAML and restores the previous owner and mode.
``profiles/research/config.yaml`` is often root:root mode 600. If this
process cannot read or write that file, it says so and leaves it untouched.

Each profile loads plugins from ``<home>/profiles/<id>/plugins/`` (the
default profile uses ``<home>/plugins/``). This script does not copy the
plugin. After it runs, symlink ``plugins/swarm-bot`` into those directories,
add ``swarm-bot`` to ``plugins.enabled``, and restart the gateway. The panel
does not restart it. ``plugins.disabled`` wins.

Hermes 0.23.6 ``delegate_task`` has no per-task model. Workers inherit the
parent model (deepseek-flash). A verifier model set with
``HERDZ_SWARM_VERIFIER_MODEL`` is stored at ``herdz.swarm.verifier_model``
for the panel label only. ``auxiliary.review.model`` is a different reviewer
and is not set here.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hermes_swarm.swarm import PROFILES, VERIFIER_MODEL_GAP  # noqa: E402

DEVELOPER_DEPTH = 2
OTHER_DEPTH = 1
DELEGATION = {
    "max_concurrent_children": 3,
    "max_iterations": 50,
    "child_timeout_seconds": 600,
    "subagent_auto_approve": False,
}
KANBAN = {
    "max_in_progress": 2,
    "max_in_progress_per_profile": 1,
    "dispatch_profiles": list(PROFILES),
}


def _load(path: Path) -> dict:
    if not path.is_file():
        return {}
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise SystemExit(f"{path} is not a mapping")
    return payload


def _merge_delegation(data: dict, profile: str) -> bool:
    current = data.get("delegation")
    if not isinstance(current, dict):
        current = {}
    desired = dict(current)
    desired.update(DELEGATION)
    desired["max_spawn_depth"] = DEVELOPER_DEPTH if profile == "developer" else OTHER_DEPTH
    if desired == current and isinstance(data.get("delegation"), dict):
        return False
    data["delegation"] = desired
    return True


def _merge_kanban(data: dict) -> bool:
    current = data.get("kanban")
    if not isinstance(current, dict):
        current = {}
    desired = dict(current)
    desired.update(KANBAN)
    desired["dispatch_profiles"] = list(PROFILES)
    if "captain-first-mate" in desired["dispatch_profiles"]:
        raise SystemExit("refusing to allow captain-first-mate")
    if desired == current and isinstance(data.get("kanban"), dict):
        return False
    data["kanban"] = desired
    return True


def _merge_verifier(data: dict, model: str) -> bool:
    if not model:
        return False
    herdz = data.get("herdz")
    if not isinstance(herdz, dict):
        herdz = {}
    swarm = herdz.get("swarm")
    if not isinstance(swarm, dict):
        swarm = {}
    if swarm.get("verifier_model") == model:
        return False
    swarm["verifier_model"] = model
    herdz["swarm"] = swarm
    data["herdz"] = herdz
    return True


def _write(path: Path, data: dict) -> None:
    previous = path.stat() if path.exists() else None
    backup = path.with_name(path.name + ".herdz-swarm.bak")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and not backup.exists():
        shutil.copy2(path, backup)
    text = yaml.safe_dump(data, sort_keys=False)
    temporary = path.with_name(f".{path.name}.herdz-swarm.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    mode = previous.st_mode if previous is not None else 0o600
    os.chmod(path, mode & 0o777)
    if previous is not None:
        try:
            os.chown(path, previous.st_uid, previous.st_gid)
        except OSError:
            pass


def _targets(home: Path) -> list[tuple[str, Path]]:
    rows = [("general", home / "config.yaml")]
    for name in PROFILES:
        if name == "general":
            continue
        rows.append((name, home / "profiles" / name / "config.yaml"))
    return rows


def apply_home(home: Path, *, verifier_model: str = "", dry_run: bool = False) -> list[str]:
    """Update one Hermes home. Returns the lines that describe what changed."""
    notes: list[str] = []
    if "captain-first-mate" in PROFILES:
        raise SystemExit("refusing to configure captain-first-mate")
    captain = home / "profiles" / "captain-first-mate" / "config.yaml"
    captain_before = captain.read_bytes() if captain.is_file() else None
    for profile, path in _targets(home):
        if profile == "captain-first-mate":
            continue
        if profile != "general" and not path.parent.is_dir():
            notes.append(f"skip {profile}: profile directory is missing")
            continue
        if not path.is_file() and profile == "general":
            notes.append(f"skip {path}: root config is missing")
            continue
        try:
            data = _load(path)
        except OSError as exc:
            notes.append(f"skip {path}: {exc.strerror or exc}")
            continue
        changed = _merge_delegation(data, profile)
        if profile == "general":
            changed = _merge_kanban(data) or changed
            changed = _merge_verifier(data, verifier_model) or changed
        if not changed:
            notes.append(f"unchanged {path}")
            continue
        notes.append(f"update {path}")
        if not dry_run:
            try:
                _write(path, data)
            except OSError as exc:
                notes.append(f"skip write {path}: {exc.strerror or exc}")
    if captain_before is not None and captain.read_bytes() != captain_before:
        raise SystemExit("captain-first-mate config was modified")
    notes.append(VERIFIER_MODEL_GAP)
    notes.append(
        "Profile plugins load from <home>/profiles/<id>/plugins/ "
        "(general uses <home>/plugins/). Symlink plugins/swarm-bot there, "
        "add swarm-bot to plugins.enabled, then restart the gateway."
    )
    return notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Set HERDZ swarm limits on a Hermes home")
    parser.add_argument("--home", default="/srv/hermes", help="Hermes home (default /srv/hermes)")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and do not write")
    args = parser.parse_args(argv)
    home = Path(args.home)
    model = os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()
    for line in apply_home(home, verifier_model=model, dry_run=args.dry_run):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
