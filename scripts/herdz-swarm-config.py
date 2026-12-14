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
import re
import shutil
import sys
from pathlib import Path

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


def _refuse_captain(path: Path) -> None:
    if "captain-first-mate" in path.parts:
        raise SystemExit("refusing to write profiles/captain-first-mate")


def _block_end(lines: list[str], start: int) -> int:
    for index in range(start + 1, len(lines)):
        if lines[index].strip() and not lines[index].startswith((" ", "\t", "#")):
            return index
    return len(lines)


def _find_block(lines: list[str], name: str) -> tuple[int, int] | None:
    for index, line in enumerate(lines):
        if re.match(rf"^{re.escape(name)}:\s*(#.*)?$", line):
            return index, _block_end(lines, index)
    return None


def _set_scalar(lines: list[str], start: int, end: int, key: str, value: str) -> int:
    rendered = f"  {key}: {value}"
    for index in range(start + 1, end):
        if lines[index].startswith(f"  {key}:"):
            comment = ""
            if "#" in lines[index]:
                comment = " #" + lines[index].split("#", 1)[1].rstrip("\n")
            lines[index] = rendered + comment + "\n"
            return end
    lines.insert(end, rendered + "\n")
    return end + 1


def _ensure_block(lines: list[str], name: str) -> tuple[int, int]:
    found = _find_block(lines, name)
    if found:
        return found
    if lines and lines[-1].strip():
        lines.append("\n")
    lines.append(f"{name}:\n")
    return len(lines) - 1, len(lines)


def _ensure_api_server_delegation(lines: list[str]) -> None:
    found = _find_block(lines, "platform_toolsets")
    if not found:
        lines.extend(["\n", "platform_toolsets:\n", "  api_server:\n", "    - delegation\n"])
        return
    start, end = found
    for index in range(start + 1, end):
        if not lines[index].startswith("  api_server:"):
            continue
        inline = lines[index].split(":", 1)[1]
        if "[" in inline:
            if "delegation" not in inline:
                lines[index] = lines[index].replace("]", ", delegation]", 1)
            return
        insert_at = index + 1
        while insert_at < end and (lines[insert_at].startswith("    - ") or not lines[insert_at].strip()):
            if "delegation" in lines[insert_at]:
                return
            insert_at += 1
        lines.insert(insert_at, "    - delegation\n")
        return
    cli_items: list[str] = []
    for index in range(start + 1, end):
        if lines[index].startswith("  cli:"):
            cursor = index + 1
            while cursor < end and lines[cursor].startswith("    - "):
                cli_items.append(lines[cursor].strip()[2:].strip())
                cursor += 1
            break
    if "delegation" not in cli_items:
        cli_items.append("delegation")
    chunk = ["  api_server:\n", *[f"    - {item}\n" for item in cli_items or ["delegation"]]]
    lines[end:end] = chunk


def edit_config_text(text: str, profile: str, *, root: bool, verifier_model: str = "") -> str:
    """Change only the swarm keys. Comments and unrelated lines stay put."""
    lines = text.splitlines(keepends=True)
    start, end = _ensure_block(lines, "delegation")
    depth = DEVELOPER_DEPTH if profile == "developer" else OTHER_DEPTH
    end = _set_scalar(lines, start, end, "max_concurrent_children", "3")
    end = _set_scalar(lines, start, end, "max_spawn_depth", str(depth))
    end = _set_scalar(lines, start, end, "max_iterations", "50")
    end = _set_scalar(lines, start, end, "child_timeout_seconds", "600")
    end = _set_scalar(lines, start, end, "subagent_auto_approve", "false")
    _ensure_api_server_delegation(lines)
    if root:
        start, end = _ensure_block(lines, "kanban")
        end = _set_scalar(lines, start, end, "max_in_progress", "2")
        end = _set_scalar(lines, start, end, "max_in_progress_per_profile", "1")
        # Replace a dispatch_profiles list in place, or add one. Never include captain.
        replaced = False
        for index in range(start + 1, end):
            if lines[index].startswith("  dispatch_profiles:"):
                # Drop following indented list items, then write the allowlist.
                cursor = index + 1
                while cursor < len(lines) and (lines[cursor].startswith("    - ") or lines[cursor].startswith("    ")):
                    del lines[cursor]
                    end -= 1
                for offset, name in enumerate(PROFILES):
                    lines.insert(index + 1 + offset, f"    - {name}\n")
                replaced = True
                break
        if not replaced:
            lines.insert(end, "  dispatch_profiles:\n" + "".join(f"    - {name}\n" for name in PROFILES))
        if verifier_model or True:
            start, end = _ensure_block(lines, "herdz")
            # swarm: sub-block
            swarm_at = None
            for index in range(start + 1, end):
                if lines[index].startswith("  swarm:"):
                    swarm_at = index
                    break
            if swarm_at is None:
                lines.insert(end, "  swarm:\n")
                swarm_at = end
                end += 1
            swarm_end = swarm_at + 1
            while swarm_end < len(lines) and lines[swarm_end].startswith("    "):
                swarm_end += 1
            def set_nested(key: str, value: str) -> None:
                nonlocal swarm_end
                for index in range(swarm_at + 1, swarm_end):
                    if lines[index].startswith(f"    {key}:"):
                        lines[index] = f"    {key}: {value}\n"
                        return
                lines.insert(swarm_end, f"    {key}: {value}\n")
                swarm_end += 1
            set_nested("parallel", "3")
            set_nested("kanban_processes", "2")
            if verifier_model:
                set_nested("verifier_model", verifier_model)
    return "".join(lines)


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
        _refuse_captain(path)
        try:
            original = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError as exc:
            notes.append(f"skip {path}: {exc.strerror or exc}")
            continue
        updated = edit_config_text(original, profile, root=profile == "general", verifier_model=verifier_model if profile == "general" else "")
        if updated == original:
            notes.append(f"unchanged {path}")
            continue
        notes.append(f"update {path}")
        if dry_run:
            continue
        try:
            _refuse_captain(path)
            previous = path.stat() if path.exists() else None
            backup = path.with_name(path.name + ".herdz-swarm.bak")
            _refuse_captain(backup)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file() and not backup.exists():
                shutil.copy2(path, backup)
            temporary = path.with_name(f".{path.name}.herdz-swarm.tmp")
            _refuse_captain(temporary)
            temporary.write_text(updated, encoding="utf-8")
            os.replace(temporary, path)
            mode = previous.st_mode & 0o777 if previous is not None else 0o600
            os.chmod(path, mode)
            if previous is not None:
                try:
                    os.chown(path, previous.st_uid, previous.st_gid)
                except OSError:
                    pass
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
