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

``profiles/general/config.yaml`` is a real profile file, separate from the
root ``config.yaml``. Both are edited. ``delegation.orchestrator_enabled``
is left as the file has it: in 0.23.6 that flag only forces every child to
be a leaf. ``delegate_task`` still runs. ``False`` does not have to be
flipped for the swarm.

When ``platform_toolsets.api_server`` is missing, the script writes the
Hermes 0.23.6 ``hermes-api-server`` default (the configurable toolsets for
those 24 core tools, including terminal and browser) unioned with the
``cli`` list, then ensures ``delegation`` is present. The key is marked
``# herdz-toolsets``. An existing unmarked list is not replaced.
``--repair-toolsets`` rewrites a list this script already wrote (the marker,
or a list that is only the cli names plus delegation and is missing terminal
or browser) back to that union. It is idempotent.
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
# Configurable names inside Hermes 0.23.6 ``hermes-api-server``.
# That composite is the api_server default: core tools minus text_to_speech,
# clarify, computer_use, and every kanban_* tool. Default-off names (video,
# kanban, discord, x_search) are not included. ``delegation`` is already in
# the composite because ``delegate_task`` is a core tool.
API_SERVER_DEFAULTS = (
    "web",
    "browser",
    "terminal",
    "file",
    "code_execution",
    "vision",
    "image_gen",
    "skills",
    "todo",
    "memory",
    "session_search",
    "connections",
    "delegation",
    "cronjob",
)


def _refuse_captain(path: Path) -> None:
    from hermes_swarm.hermes_skills import EXCLUDED_PROFILES

    if any(part in EXCLUDED_PROFILES for part in path.parts):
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


def _key_indent(line: str, key: str) -> int | None:
    """Indent of a mapping key, or None when the line is not that key."""
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    stripped = line.lstrip(" ")
    if line[: len(line) - len(stripped)] != " " * (len(line) - len(stripped)):
        return None
    if not stripped.startswith(key + ":"):
        return None
    return len(line) - len(stripped)


def _item_value(line: str) -> str:
    stripped = line.lstrip(" ")
    body = stripped[1:].strip() if stripped.startswith("-") else stripped
    if body.startswith("-"):
        body = body[1:].strip()
    return body.split("#", 1)[0].strip().strip("'\"")


def _is_sequence_item(line: str, key_indent: int) -> bool:
    if not line.strip() or line.lstrip().startswith("#"):
        return False
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    return stripped.startswith("-") and indent >= key_indent


def _sequence_items(lines: list[str], key_index: int, key_indent: int) -> tuple[list[int], list[str]]:
    """Item line indexes and values at the key's indent or deeper."""
    indexes: list[int] = []
    values: list[str] = []
    cursor = key_index + 1
    while cursor < len(lines):
        line = lines[cursor]
        if not line.strip():
            nxt = cursor + 1
            while nxt < len(lines) and not lines[nxt].strip():
                nxt += 1
            if nxt < len(lines) and _is_sequence_item(lines[nxt], key_indent):
                cursor += 1
                continue
            break
        if line.lstrip().startswith("#"):
            nxt = cursor + 1
            while nxt < len(lines) and (not lines[nxt].strip() or lines[nxt].lstrip().startswith("#")):
                nxt += 1
            if nxt < len(lines) and _is_sequence_item(lines[nxt], key_indent):
                cursor += 1
                continue
            break
        if _is_sequence_item(line, key_indent):
            indexes.append(cursor)
            values.append(_item_value(line))
            cursor += 1
            continue
        break
    return indexes, values


def _flow_values(rest: str) -> list[str] | None:
    if "[" not in rest or "]" not in rest:
        return None
    body = rest.split("[", 1)[1].split("]", 1)[0]
    return [part.strip().strip("'\"") for part in body.split(",") if part.strip()]


def _write_items(indent: int, names: list[str]) -> list[str]:
    pad = " " * indent
    return [f"{pad}- {name}\n" for name in names]


def _replace_sequence(lines: list[str], key_index: int, names: list[str]) -> None:
    """Rewrite one sequence. Item indent may equal the key indent."""
    line = lines[key_index]
    indent = len(line) - len(line.lstrip(" "))
    rest = line.split(":", 1)[1]
    flow = _flow_values(rest)
    if flow is not None:
        if flow == names:
            return
        before, after = rest.split("[", 1)
        after = after.split("]", 1)[1]
        lines[key_index] = line.split(":", 1)[0] + ":" + before + "[" + ", ".join(names) + "]" + after
        if not lines[key_index].endswith("\n"):
            lines[key_index] += "\n"
        return
    indexes, values = _sequence_items(lines, key_index, indent)
    if values == names:
        return
    item_indent = indent
    if indexes:
        sample = lines[indexes[0]]
        item_indent = len(sample) - len(sample.lstrip(" "))
        del lines[indexes[0] : indexes[-1] + 1]
    for offset, rendered in enumerate(_write_items(item_indent, names)):
        lines.insert(key_index + 1 + offset, rendered)


def _find_key(lines: list[str], start: int, end: int, key: str) -> int | None:
    for index in range(start + 1, end):
        if _key_indent(lines[index], key) is not None:
            return index
    return None


def _append_name(lines: list[str], key_index: int, name: str) -> None:
    """Add one sequence entry. Existing entries stay, including a shorter list."""
    line = lines[key_index]
    indent = len(line) - len(line.lstrip(" "))
    rest = line.split(":", 1)[1]
    flow = _flow_values(rest)
    if flow is not None:
        if name in flow:
            return
        _replace_sequence(lines, key_index, [*flow, name])
        return
    indexes, values = _sequence_items(lines, key_index, indent)
    if name in values:
        return
    item_indent = indent
    if indexes:
        sample = lines[indexes[-1]]
        item_indent = len(sample) - len(sample.lstrip(" "))
        lines.insert(indexes[-1] + 1, f"{' ' * item_indent}- {name}\n")
        return
    lines.insert(key_index + 1, f"{' ' * indent}- {name}\n")


TOOLSET_MARK = "herdz-toolsets"


def _union_toolsets(cli_names: list[str]) -> list[str]:
    names = list(API_SERVER_DEFAULTS)
    for item in cli_names:
        if item and item not in names:
            names.append(item)
    if "delegation" not in names:
        names.append("delegation")
    return names


def _cli_names(lines: list[str], start: int, end: int) -> list[str]:
    cli_at = _find_key(lines, start, end, "cli")
    if cli_at is None:
        return []
    flow = _flow_values(lines[cli_at].split(":", 1)[1])
    if flow is not None:
        return list(flow)
    _, items = _sequence_items(lines, cli_at, _key_indent(lines[cli_at], "cli") or 0)
    return items


def _script_wrote_list(line: str, values: list[str], cli_names: list[str]) -> bool:
    if TOOLSET_MARK in line:
        return True
    if not values or not set(values) <= (set(cli_names) | {"delegation"}):
        return False
    return "terminal" not in values or "browser" not in values


def _ensure_mark(lines: list[str], key_index: int) -> None:
    if TOOLSET_MARK in lines[key_index]:
        return
    body = lines[key_index][:-1] if lines[key_index].endswith("\n") else lines[key_index]
    if "#" not in body:
        body += f"  # {TOOLSET_MARK}"
    lines[key_index] = body + "\n"


def _ensure_api_server_delegation(lines: list[str], *, repair: bool = False) -> None:
    found = _find_block(lines, "platform_toolsets")
    if not found:
        names = _union_toolsets([])
        chunk = ["platform_toolsets:\n", f"  api_server:  # {TOOLSET_MARK}\n", *_write_items(2, names)]
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.extend(chunk)
        return
    start, end = found
    cli_names = _cli_names(lines, start, end)
    api_at = _find_key(lines, start, end, "api_server")
    if api_at is not None:
        flow = _flow_values(lines[api_at].split(":", 1)[1])
        if flow is None:
            _, values = _sequence_items(lines, api_at, _key_indent(lines[api_at], "api_server") or 0)
        else:
            values = flow
        if repair and _script_wrote_list(lines[api_at], values, cli_names):
            _replace_sequence(lines, api_at, _union_toolsets(cli_names))
            _ensure_mark(lines, api_at)
            return
        _append_name(lines, api_at, "delegation")
        return
    end = _block_end(lines, start)
    lines[end:end] = [f"  api_server:  # {TOOLSET_MARK}\n", *_write_items(2, _union_toolsets(cli_names))]


def edit_config_text(text: str, profile: str, *, root: bool, verifier_model: str = "", repair_toolsets: bool = False) -> str:
    """Change only the swarm keys. Comments and unrelated lines stay put."""
    if text.strip() in {"{}", "---", "null", "~"}:
        text = ""
    lines = text.splitlines(keepends=True)
    start, end = _ensure_block(lines, "delegation")
    depth = DEVELOPER_DEPTH if profile == "developer" else OTHER_DEPTH
    end = _set_scalar(lines, start, end, "max_concurrent_children", "3")
    end = _set_scalar(lines, start, end, "max_spawn_depth", str(depth))
    end = _set_scalar(lines, start, end, "max_iterations", "50")
    end = _set_scalar(lines, start, end, "child_timeout_seconds", "600")
    end = _set_scalar(lines, start, end, "subagent_auto_approve", "false")
    _ensure_api_server_delegation(lines, repair=repair_toolsets)
    if root:
        start, end = _ensure_block(lines, "kanban")
        end = _set_scalar(lines, start, end, "max_in_progress", "2")
        end = _set_scalar(lines, start, end, "max_in_progress_per_profile", "1")
        # Replace a dispatch_profiles list in place, or add one. Never include captain.
        # Sequence items may sit at the key's own indent (valid YAML) or deeper.
        profile_key = _find_key(lines, start, _block_end(lines, start), "dispatch_profiles")
        if profile_key is None:
            end = _block_end(lines, start)
            lines.insert(end, "  dispatch_profiles:\n" + "".join(_write_items(2, list(PROFILES))))
        else:
            _replace_sequence(lines, profile_key, list(PROFILES))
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


def _targets(home: Path) -> list[tuple[str, Path, bool]]:
    """(profile, path, root). Root kanban lives only on ``<home>/config.yaml``.

    ``profiles/general/config.yaml`` is its own file and gets the same
    delegation and api_server edits as the other profiles.
    """
    rows = [("general", home / "config.yaml", True)]
    general_profile = home / "profiles" / "general" / "config.yaml"
    if general_profile.is_file():
        rows.append(("general", general_profile, False))
    for name in PROFILES:
        if name == "general":
            continue
        rows.append((name, home / "profiles" / name / "config.yaml", False))
    return rows


def require_yaml(text: str, path: Path) -> None:
    """Refuse a write when the edited text is not YAML."""
    import yaml

    try:
        yaml.safe_load(text)
    except Exception as exc:
        raise SystemExit(f"refusing to write {path}: edited YAML did not parse ({exc})") from exc


def apply_home(home: Path, *, verifier_model: str = "", dry_run: bool = False, repair_toolsets: bool = False) -> list[str]:
    """Update one Hermes home. Returns the lines that describe what changed."""
    notes: list[str] = []
    from hermes_swarm.hermes_skills import EXCLUDED_PROFILES

    if EXCLUDED_PROFILES.intersection(PROFILES):
        raise SystemExit("refusing to configure captain-first-mate")
    captain = home / "profiles" / "captain-first-mate" / "config.yaml"
    captain_before = captain.read_bytes() if captain.is_file() else None
    for profile, path, root in _targets(home):
        if profile == "captain-first-mate":
            continue
        if not root and profile != "general" and not path.parent.is_dir():
            notes.append(f"skip {profile}: profile directory is missing")
            continue
        if not path.is_file() and root:
            notes.append(f"skip {path}: root config is missing")
            continue
        if not path.is_file():
            notes.append(f"skip {path}: config is missing")
            continue
        _refuse_captain(path)
        try:
            original = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError as exc:
            notes.append(f"skip {path}: {exc.strerror or exc}")
            continue
        updated = edit_config_text(
            original,
            profile,
            root=root,
            verifier_model=verifier_model if root else "",
            repair_toolsets=repair_toolsets,
        )
        if updated != original:
            require_yaml(updated, path)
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
    parser.add_argument(
        "--repair-toolsets",
        action="store_true",
        help="Restore api_server lists this script wrote to the default set union the cli list",
    )
    args = parser.parse_args(argv)
    home = Path(args.home)
    model = os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()
    for line in apply_home(home, verifier_model=model, dry_run=args.dry_run, repair_toolsets=args.repair_toolsets):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
