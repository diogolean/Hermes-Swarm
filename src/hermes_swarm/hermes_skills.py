"""Hermes-native skill and plugin toggles for the HERDZ panel.

Hermes already stores this per profile:

- ``skills.disabled`` hides a skill. Anything not listed stays available.
  ``hermes-agent`` cannot be disabled.
- ``plugins.enabled`` is the allow-list. ``plugins.disabled`` always wins.
  That is what ``hermes plugins enable`` / ``disable`` writes.

The HERDZ agent ``general`` is the Hermes default profile, so its file is
``<home>/config.yaml``. Every other agent uses ``<home>/profiles/<id>/config.yaml``.

The panel chat calls the model with a prompt HERDZ builds, so the same
allow-list is injected on the next turn. Writing the config does not restart
Hermes. Captain profiles are never opened.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import yaml

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_ESSENTIAL = frozenset({"hermes-agent"})
_CODE_WRITING = frozenset({"developer", "automation"})
_REPO_READERS = frozenset({"developer", "automation", "general"})
_INSTALLED = (
    {
        "name": "ponytail",
        "kind": "plugin",
        "title": "Ponytail",
        "blurb": "Lazy senior dev mode. On for code-writing agents.",
    },
    {
        "name": "spec-driven-development",
        "kind": "skill",
        "title": "Spec-driven development",
        "blurb": "Agent Skills: write the spec before the code.",
    },
    {
        "name": "addy-test-driven-development",
        "kind": "skill",
        "title": "Test-driven development",
        "blurb": "Agent Skills: red, green, refactor.",
    },
    {
        "name": "code-review-and-quality",
        "kind": "skill",
        "title": "Code review and quality",
        "blurb": "Agent Skills: review before merge.",
    },
    {
        "name": "graphify",
        "kind": "skill",
        "title": "Graphify",
        "blurb": "Read a repository through its code graph. CLI venv lives beside the home directory.",
    },
    {
        "name": "omniroute",
        "kind": "program",
        "title": "OmniRoute",
        "blurb": "Host user service on 127.0.0.1:20128. Not wired in. Containers cannot reach host loopback.",
    },
)
_LIST_KEYS = {
    ("skills", "disabled"),
    ("plugins", "enabled"),
    ("plugins", "disabled"),
}
_TURN_STALE_SECONDS = 400
_EXCERPT_CHARS = 2500


class HermesSkillError(ValueError):
    """A skill toggle cannot be saved."""


# The panel must never create or modify files under these profile directories.
EXCLUDED_PROFILES = frozenset({"captain-first-mate"})


def is_captain(agent_id: str) -> bool:
    """True for profiles HERDZ must not write. ``EXCLUDED_PROFILES`` is the explicit set."""
    folded = (agent_id or "").strip().lower()
    if folded in EXCLUDED_PROFILES:
        return True
    return "captain" in folded or "firstmate" in folded or "first-mate" in folded


def config_path(home: Path, agent_id: str) -> Path:
    """Profile config Hermes reads for this HERDZ agent."""
    if is_captain(agent_id):
        raise HermesSkillError("captain skills stay independent of HERDZ")
    if agent_id in {"", "general", "default"}:
        return home / "config.yaml"
    if not _NAME.fullmatch(agent_id or ""):
        raise HermesSkillError("agent id is invalid")
    return home / "profiles" / agent_id / "config.yaml"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _under_home(home: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(home.resolve())
    except (OSError, ValueError):
        return False
    return True


def _skip_path(path: Path) -> bool:
    folded = [part.lower() for part in path.parts]
    blocked = {"firstmate", "first-mate", ".git", "node_modules", "__pycache__", "captain"}
    return any(part in blocked or "firstmate" in part for part in folded)


def _frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        loaded = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        loaded = {}
    if not isinstance(loaded, dict):
        return {}
    out: dict[str, str] = {}
    for key in ("name", "description", "version", "author", "source"):
        value = loaded.get(key)
        if isinstance(value, (str, int, float)):
            out[key] = str(value).strip()
    metadata = loaded.get("metadata")
    if isinstance(metadata, dict) and not out.get("version") and metadata.get("version"):
        out["version"] = str(metadata["version"]).strip()
    return out


def _item_id(kind: str, name: str) -> str:
    return f"{kind}:{name}"


def _parse_id(item_id: str) -> tuple[str, str]:
    kind, _, name = (item_id or "").partition(":")
    if kind not in {"skill", "plugin", "program"} or not _NAME.fullmatch(name or ""):
        raise HermesSkillError("skill id is invalid")
    return kind, name


def default_enabled(agent_id: str, name: str) -> bool:
    """Defaults for the skills and plugins installed on this host today."""
    if name == "omniroute":
        return False
    if name == "ponytail":
        return agent_id in _CODE_WRITING
    if name in {"spec-driven-development", "addy-test-driven-development", "code-review-and-quality"}:
        return agent_id in _CODE_WRITING
    if name == "graphify":
        return agent_id in _REPO_READERS
    return True


def _agents(home: Path) -> list[str]:
    names = ["general"]
    profiles = home / "profiles"
    if not profiles.is_dir():
        return names
    for path in sorted(profiles.iterdir()):
        if not path.is_dir() or path.name.startswith(".") or path.name == "general":
            continue
        if is_captain(path.name):
            continue
        if (path / "config.yaml").is_file() or (path / "SOUL.md").is_file():
            names.append(path.name)
    return names


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def read_lists(text: str) -> dict[str, list[str]]:
    """Pull the three Hermes lists without loading the rest of the file."""
    found = {"skills.disabled": [], "plugins.enabled": [], "plugins.disabled": []}
    section = ""
    active = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0 and line.endswith(":") and not line.startswith("- "):
            section = line[:-1].strip()
            active = ""
            continue
        if indent == 0:
            section = ""
            active = ""
            continue
        if indent == 2 and ":" in line and not line.startswith("- "):
            key = line.split(":", 1)[0].strip()
            active = ""
            if (section, key) in _LIST_KEYS:
                bucket = found[f"{section}.{key}"]
                rest = line.split(":", 1)[1].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    bucket.extend(_inline_items(rest))
                elif rest == "":
                    active = f"{section}.{key}"
            continue
        if active and indent >= 4 and line.startswith("- "):
            item = line[2:].strip().strip("'\"")
            if _NAME.fullmatch(item or ""):
                found[active].append(item)
            continue
        if indent <= 2:
            active = ""
    return found


def _inline_items(rest: str) -> list[str]:
    body = rest[1:-1].strip()
    if not body:
        return []
    items = []
    for part in body.split(","):
        item = part.strip().strip("'\"")
        if _NAME.fullmatch(item or ""):
            items.append(item)
    return items


def _list_block(key: str, values: list[str]) -> list[str]:
    if not values:
        return [f"  {key}: []"]
    return [f"  {key}:"] + [f"    - {value}" for value in values]


def _section_end(lines: list[str], start: int) -> int:
    for index in range(start + 1, len(lines)):
        raw = lines[index]
        if raw.strip() and not raw.startswith(" ") and not raw.startswith("\t") and not raw.lstrip().startswith("#"):
            return index
    return len(lines)


def set_list(text: str, section: str, key: str, values: list[str]) -> str:
    """Replace one list and leave every other line in place."""
    if (section, key) not in _LIST_KEYS:
        raise HermesSkillError("config list is invalid")
    clean = [value for value in values if _NAME.fullmatch(value or "")]
    lines = text.splitlines()
    section_at = next((index for index, line in enumerate(lines) if line.startswith(f"{section}:")), None)
    block = _list_block(key, clean)
    if section_at is None:
        addition = ([""] if lines and lines[-1].strip() else []) + [f"{section}:"] + block
        merged = lines + addition
        return "\n".join(merged).rstrip() + "\n"
    end = _section_end(lines, section_at)
    key_at = None
    for index in range(section_at + 1, end):
        if lines[index].startswith(f"  {key}:"):
            key_at = index
            break
    if key_at is None:
        merged = lines[: section_at + 1] + block + lines[section_at + 1 :]
        return "\n".join(merged).rstrip() + "\n"
    inline = lines[key_at].split(":", 1)[1].strip()
    body_end = key_at + 1
    if inline == "":
        while body_end < end:
            raw = lines[body_end]
            if not raw.strip() or raw.lstrip().startswith("#") or raw.startswith("    ") or raw.startswith("\t"):
                body_end += 1
                continue
            break
    merged = lines[:key_at] + block + lines[body_end:]
    return "\n".join(merged).rstrip() + "\n"


def _merge(existing: list[str], additions: set[str], removals: set[str]) -> list[str]:
    kept = [item for item in existing if item not in removals]
    for item in sorted(additions):
        if item not in kept and item not in removals:
            kept.append(item)
    return kept


def _enabled_flags(lists: dict[str, list[str]]) -> dict[str, bool]:
    skill_off = set(lists["skills.disabled"])
    plugin_on = set(lists["plugins.enabled"])
    plugin_off = set(lists["plugins.disabled"])
    flags: dict[str, bool] = {}
    for name in skill_off:
        flags[_item_id("skill", name)] = False
    for name in plugin_on:
        flags[_item_id("plugin", name)] = name not in plugin_off
    for name in plugin_off:
        flags[_item_id("plugin", name)] = False
    return flags


def _skill_enabled(lists: dict[str, list[str]], name: str) -> bool:
    if name in _ESSENTIAL:
        return True
    return name not in set(lists["skills.disabled"])


def _plugin_enabled(lists: dict[str, list[str]], name: str) -> bool:
    if name in set(lists["plugins.disabled"]):
        return False
    return name in set(lists["plugins.enabled"])


def _current_enabled(lists: dict[str, list[str]], kind: str, name: str) -> bool:
    if kind == "program":
        return False
    if kind == "plugin":
        return _plugin_enabled(lists, name)
    return _skill_enabled(lists, name)


def _apply_lists(text: str, before: dict[str, list[str]], after: dict[str, list[str]]) -> str:
    updated = text or ""
    for section, key, bucket in (
        ("plugins", "enabled", "plugins.enabled"),
        ("plugins", "disabled", "plugins.disabled"),
        ("skills", "disabled", "skills.disabled"),
    ):
        if before.get(bucket) != after.get(bucket):
            updated = set_list(updated, section, key, after[bucket])
    return updated


def _backup(home: Path, agent_id: str, path: Path) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_agent = "general" if agent_id in {"", "general", "default"} else agent_id
    dest = home / "swarm-bot" / "config-backups" / safe_agent / f"{stamp}-{uuid.uuid4().hex[:8]}-config.yaml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(path.read_bytes() if path.is_file() else b"")
    dest.chmod(0o600)
    try:
        return dest.relative_to(home.resolve()).as_posix()
    except ValueError:
        return dest.name


def _write_config(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if path.is_file():
        mode = path.stat().st_mode & 0o777
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    os.chmod(temporary, mode or 0o600)
    os.replace(temporary, path)


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _log_path(home: Path) -> Path:
    return home / "swarm-bot" / "hermes-skill-changes.jsonl"


def _append_log(home: Path, row: dict[str, Any]) -> dict[str, Any]:
    path = _log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=True) + "\n")
        path.chmod(0o600)
    return row


def changelog(home: Path, limit: int = 40) -> list[dict[str, Any]]:
    path = _log_path(home)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append({key: row.get(key) for key in ("id", "ts", "who", "agent", "skill", "kind", "before", "after", "action")})
    return list(reversed(rows[-max(1, limit) :]))


def _load_entry(home: Path, entry_id: str) -> dict[str, Any]:
    path = _log_path(home)
    if not path.is_file():
        raise HermesSkillError("change log entry was not found")
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("id") == entry_id:
            return row
    raise HermesSkillError("change log entry was not found")


def _mutate(home: Path, agent_id: str, mutator, who: str, action: str, changes: list[tuple[str, str, bool, bool]]) -> dict[str, Any]:
    """Backup, write, and log. ``changes`` is (item id, kind, before, after)."""
    if is_captain(agent_id):
        raise HermesSkillError("captain skills stay independent of HERDZ")
    path = config_path(home, agent_id)
    lock_path = home / "swarm-bot" / "config-locks" / (path.name + ".lock")
    with _file_lock(lock_path):
        original = _read_text(path)
        before_lists = read_lists(original)
        lists = {key: list(value) for key, value in before_lists.items()}
        mutator(lists)
        lists["skills.disabled"] = [item for item in lists["skills.disabled"] if item not in _ESSENTIAL]
        updated = _apply_lists(original, before_lists, lists)
        real = [item for item in changes if item[2] != item[3]]
        backup = ""
        if real:
            if path.is_file():
                backup = _backup(home, agent_id, path)
            _write_config(path, updated)
        logged = []
        for item_id, kind, before, after in real:
            logged.append(
                _append_log(
                    home,
                    {
                        "id": uuid.uuid4().hex[:12],
                        "ts": _now(),
                        "who": who or "diogo",
                        "agent": "general" if agent_id in {"", "default"} else agent_id,
                        "skill": item_id,
                        "kind": kind,
                        "before": bool(before),
                        "after": bool(after),
                        "action": action,
                        "backup": backup,
                    },
                )
            )
            logged[-1].pop("backup", None)
    return {"agent": "general" if agent_id in {"", "default"} else agent_id, "changes": logged}


def _desired_mutation(lists: dict[str, list[str]], kind: str, name: str, enabled: bool) -> tuple[bool, bool]:
    before = _current_enabled(lists, kind, name)
    if kind == "program":
        raise HermesSkillError("OmniRoute is not wired in")
    if kind == "skill" and name in _ESSENTIAL and not enabled:
        raise HermesSkillError("The hermes-agent skill stays on")
    if kind == "plugin":
        enabled_set = set(lists["plugins.enabled"])
        disabled_set = set(lists["plugins.disabled"])
        if enabled:
            enabled_set.add(name)
            disabled_set.discard(name)
        else:
            enabled_set.discard(name)
            disabled_set.add(name)
        lists["plugins.enabled"] = _merge(lists["plugins.enabled"], enabled_set, set(lists["plugins.enabled"]) - enabled_set)
        lists["plugins.disabled"] = _merge(lists["plugins.disabled"], disabled_set, set(lists["plugins.disabled"]) - disabled_set)
    else:
        disabled_set = set(lists["skills.disabled"])
        if enabled:
            disabled_set.discard(name)
        else:
            disabled_set.add(name)
        lists["skills.disabled"] = _merge(lists["skills.disabled"], disabled_set, set(lists["skills.disabled"]) - disabled_set)
    after = _current_enabled(lists, kind, name)
    return before, after


def set_enabled(home: Path, agent_id: str, item_id: str, enabled: bool, who: str, action: str = "set") -> dict[str, Any]:
    kind, name = _parse_id(item_id)
    if kind == "program" or name == "omniroute":
        raise HermesSkillError("OmniRoute stays off until it is wired in")
    known = {row["name"] for row in _INSTALLED} | {item["name"] for item in discover(home)}
    if name not in known and name not in _ESSENTIAL:
        raise HermesSkillError("skill was not found on this host")
    recorded: list[tuple[str, str, bool, bool]] = []

    def mutate(lists: dict[str, list[str]]) -> None:
        before, after = _desired_mutation(lists, kind, name, enabled)
        recorded.append((item_id, kind, before, after))

    result = _mutate(home, agent_id, mutate, who, action, recorded)
    result["id"] = item_id
    result["enabled"] = _current_enabled(read_lists(_read_text(config_path(home, agent_id))), kind, name)
    return result


def revert_change(home: Path, entry_id: str, who: str) -> dict[str, Any]:
    if not _NAME.fullmatch(entry_id or "") and not re.fullmatch(r"[0-9a-f]{12}", entry_id or ""):
        raise HermesSkillError("change log entry was not found")
    row = _load_entry(home, entry_id)
    agent_id = str(row.get("agent") or "")
    item_id = str(row.get("skill") or "")
    if is_captain(agent_id):
        raise HermesSkillError("captain skills stay independent of HERDZ")
    return set_enabled(home, agent_id, item_id, bool(row.get("before")), who, action="revert")


def _defaults_marker(home: Path) -> Path:
    return home / "swarm-bot" / "hermes-skill-defaults.json"


def plan_defaults(home: Path) -> list[dict[str, Any]]:
    """Changes ensure_defaults would write. Does not touch config files."""
    seeded: set[str] = set()
    marker = _defaults_marker(home)
    if marker.is_file():
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                seeded = {str(item) for item in payload.get("agents") or []}
        except (OSError, json.JSONDecodeError):
            seeded = set()
    planned: list[dict[str, Any]] = []
    for agent_id in _agents(home):
        if agent_id in seeded or is_captain(agent_id):
            continue
        lists = read_lists(_read_text(config_path(home, agent_id)))
        for spec in _INSTALLED:
            if spec["kind"] == "program":
                continue
            wanted = default_enabled(agent_id, spec["name"])
            before = _current_enabled(lists, spec["kind"], spec["name"])
            if before != wanted:
                planned.append(
                    {
                        "agent": agent_id,
                        "skill": _item_id(spec["kind"], spec["name"]),
                        "before": before,
                        "after": wanted,
                    }
                )
    return planned


def ensure_defaults(home: Path, who: str = "diogo") -> list[str]:
    """Seed installed-by-us items once per agent. Later toggles are left alone."""
    marker = _defaults_marker(home)
    seeded: set[str] = set()
    if marker.is_file():
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                seeded = {str(item) for item in payload.get("agents") or []}
        except (OSError, json.JSONDecodeError):
            seeded = set()
    touched: list[str] = []
    for agent_id in _agents(home):
        if agent_id in seeded or is_captain(agent_id):
            continue
        path = config_path(home, agent_id)
        lists = read_lists(_read_text(path))
        recorded: list[tuple[str, str, bool, bool]] = []

        def mutate(current: dict[str, list[str]]) -> None:
            for spec in _INSTALLED:
                if spec["kind"] == "program":
                    continue
                wanted = default_enabled(agent_id, spec["name"])
                before, after = _desired_mutation(current, spec["kind"], spec["name"], wanted)
                recorded.append((_item_id(spec["kind"], spec["name"]), spec["kind"], before, after))

        _mutate(home, agent_id, mutate, who, "default", recorded)
        seeded.add(agent_id)
        touched.append(agent_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"applied_at": _now(), "agents": sorted(seeded)}, indent=2) + "\n", encoding="utf-8")
    marker.chmod(0o600)
    return touched


_PROBE_AT = 0.0
_PROBE_VALUE = False


def _omniroute_listening() -> bool:
    global _PROBE_AT, _PROBE_VALUE
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("HERMES_OMNIROUTE_PROBE") != "1":
        return False
    now = time.time()
    if now - _PROBE_AT < 30:
        return _PROBE_VALUE
    try:
        with socket.create_connection(("127.0.0.1", 20128), timeout=0.2):
            _PROBE_VALUE = True
    except OSError:
        _PROBE_VALUE = False
    _PROBE_AT = now
    return _PROBE_VALUE


def _graphify_note(home: Path) -> str:
    venv = home / ".local" / "share" / "graphify-venv"
    if venv.is_dir():
        return "venv .local/share/graphify-venv"
    return ""


def discover(home: Path) -> list[dict[str, Any]]:
    """Hermes skills and plugins under this home. Captain trees are not walked."""
    rows: dict[str, dict[str, Any]] = {}
    skills_root = home / "skills"
    if skills_root.is_dir() and not _skip_path(skills_root):
        for skill_md in sorted(skills_root.rglob("SKILL.md")):
            if not _under_home(home, skill_md) or _skip_path(skill_md):
                continue
            try:
                parts = skill_md.relative_to(skills_root).parts
            except ValueError:
                continue
            if len(parts) == 2:
                category, directory = "", parts[0]
            elif len(parts) == 3:
                category, directory = parts[0], parts[1]
            else:
                continue
            try:
                meta = _frontmatter(skill_md.read_text(encoding="utf-8", errors="replace")[:8000])
            except OSError:
                continue
            name = meta.get("name") or directory
            if not _NAME.fullmatch(name):
                name = directory
            if not _NAME.fullmatch(name):
                continue
            rel = skill_md.relative_to(home).as_posix()
            rows[_item_id("skill", name)] = {
                "id": _item_id("skill", name),
                "name": name,
                "title": name,
                "kind": "skill",
                "category": category,
                "description": (meta.get("description") or "")[:240],
                "version": (meta.get("version") or "")[:40],
                "source": (meta.get("source") or meta.get("author") or category or "built-in")[:160],
                "path": rel,
                "present": True,
                "wired": True,
            }
    plugins_root = home / "plugins"
    if plugins_root.is_dir():
        for child in sorted(plugins_root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or _skip_path(child):
                continue
            if not _under_home(home, child):
                continue
            manifest = next((child / candidate for candidate in ("plugin.yaml", "plugin.yml", "manifest.yaml") if (child / candidate).is_file()), None)
            init = child / "__init__.py"
            if manifest is None and not init.is_file():
                continue
            meta: dict[str, str] = {}
            if manifest is not None:
                try:
                    loaded = yaml.safe_load(manifest.read_text(encoding="utf-8", errors="replace")[:8000]) or {}
                except (OSError, yaml.YAMLError):
                    loaded = {}
                if isinstance(loaded, dict):
                    for key in ("name", "description", "version", "author"):
                        value = loaded.get(key)
                        if isinstance(value, (str, int, float)):
                            meta[key] = str(value).strip()
            name = meta.get("name") or child.name
            if not _NAME.fullmatch(name):
                name = child.name
            if not _NAME.fullmatch(name):
                continue
            rows[_item_id("plugin", name)] = {
                "id": _item_id("plugin", name),
                "name": name,
                "title": name,
                "kind": "plugin",
                "category": "",
                "description": (meta.get("description") or "")[:240],
                "version": (meta.get("version") or "")[:40],
                "source": (meta.get("author") or "plugin")[:160],
                "path": child.relative_to(home).as_posix(),
                "present": True,
                "wired": True,
            }
    return [rows[key] for key in sorted(rows)]


def _installed_row(home: Path, spec: dict[str, str], discovered: dict[str, dict[str, Any]]) -> dict[str, Any]:
    item_id = _item_id(spec["kind"], spec["name"])
    found = discovered.get(item_id)
    row = {
        "id": item_id,
        "name": spec["name"],
        "title": spec["title"],
        "kind": spec["kind"],
        "category": (found or {}).get("category") or "",
        "description": (found or {}).get("description") or spec["blurb"],
        "version": (found or {}).get("version") or "",
        "source": (found or {}).get("source") or "installed on this host",
        "path": (found or {}).get("path") or "",
        "present": bool(found) or spec["kind"] == "program",
        "wired": spec["kind"] != "program",
        "group": "installed",
    }
    if spec["name"] == "graphify":
        note = _graphify_note(home)
        if note:
            row["source"] = note
            row["present"] = True
    if spec["name"] == "omniroute":
        listening = _omniroute_listening()
        row["path"] = "127.0.0.1:20128"
        row["source"] = "host user service omniroute.service"
        row["present"] = listening
        row["wired"] = False
        row["version"] = row["version"] or ""
        if listening:
            row["description"] = spec["blurb"] + " Listening on this host."
    return row


def catalog(home: Path, agent_id: str = "") -> dict[str, Any]:
    if agent_id and is_captain(agent_id):
        raise HermesSkillError("captain skills stay independent of HERDZ")
    discovered = discover(home)
    by_id = {row["id"]: row for row in discovered}
    installed_ids = {_item_id(spec["kind"], spec["name"]) for spec in _INSTALLED}
    installed = [_installed_row(home, spec, by_id) for spec in _INSTALLED]
    native = []
    for row in discovered:
        if row["id"] in installed_ids:
            continue
        item = dict(row)
        item["group"] = "native"
        item["wired"] = True
        native.append(item)
    lists = read_lists(_read_text(config_path(home, agent_id))) if agent_id else None
    for row in installed + native:
        row["locked"] = row["name"] in _ESSENTIAL or row["kind"] == "program"
        row["reason"] = ""
        if row["name"] in _ESSENTIAL:
            row["reason"] = "This skill stays on."
        elif row["kind"] == "program":
            row["reason"] = "Shown as available. Off, because it is not wired in."
        if lists is None:
            row["enabled"] = None
            continue
        if row["kind"] == "program":
            row["enabled"] = False
        elif row["kind"] == "plugin":
            row["enabled"] = bool(row.get("present")) and _plugin_enabled(lists, row["name"])
        else:
            row["enabled"] = bool(row.get("present")) and _skill_enabled(lists, row["name"])
    return {
        "agent": agent_id or "",
        "native": native,
        "installed": installed,
        "changelog": changelog(home),
        "mechanism": "skills.disabled and plugins.enabled in the profile config.yaml",
    }


def enabled_ids(home: Path, agent_id: str) -> list[str]:
    if not agent_id or is_captain(agent_id):
        return []
    view = catalog(home, agent_id)
    names = [row["id"] for row in view["installed"] + view["native"] if row.get("enabled")]
    return sorted(names)


def enabled_snapshot(home: Path, agent_id: str) -> str:
    try:
        return json.dumps(enabled_ids(home, agent_id), ensure_ascii=True)
    except (OSError, HermesSkillError):
        return "[]"


def _excerpt_file(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    chunk: list[str] = []
    total = 0
    for line in text.splitlines():
        chunk.append(line)
        total += len(line) + 1
        if total >= _EXCERPT_CHARS:
            break
    return "\n".join(chunk).strip()


def _plugin_excerpt(directory: Path) -> str:
    if not directory.is_dir():
        return ""
    preferred: list[Path] = []
    for current, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if name not in {".git", "node_modules", "__pycache__"} and "firstmate" not in name.lower()]
        for name in files:
            path = Path(current) / name
            if _skip_path(path):
                continue
            if name == "SKILL.md" or (path.suffix in {".md", ".mdc"} and "rule" in path.as_posix().lower()):
                preferred.append(path)
    preferred.sort(key=lambda item: (0 if item.name == "SKILL.md" else 1, len(item.as_posix())))
    for path in preferred[:1]:
        text = _excerpt_file(path)
        if text:
            return text
    return ""


def turn_preamble(home: Path, agent_id: str) -> str:
    """Text the next HERDZ turn should see for the skills enabled right now."""
    if not agent_id or is_captain(agent_id):
        return ""
    try:
        view = catalog(home, agent_id)
    except (OSError, HermesSkillError):
        return ""
    rows = view["installed"] + view["native"]
    from hermes_swarm.native_settings import toolset_context

    note = toolset_context(home, agent_id)
    if not any(row.get("present") for row in rows):
        return note
    enabled = [row for row in rows if row.get("enabled")]
    lines = [f'<hermes_skills agent="{agent_id}">', "Enabled for this turn:"]
    for row in enabled:
        desc = row.get("description") or ""
        lines.append(f"- {row['name']} ({row['kind']}, {row['group']}): {desc}")
    disabled_installed = [row["name"] for row in view["installed"] if row.get("present") and not row.get("enabled")]
    if disabled_installed:
        lines.append("Disabled for this agent, do not follow them: " + ", ".join(disabled_installed) + ".")
    lines.append("OmniRoute is off and is not wired, so this turn cannot call it.")
    lines.append("</hermes_skills>")
    excerpts: list[str] = []
    for row in view["installed"]:
        if not row.get("enabled") or row["kind"] == "program":
            continue
        path = home / str(row.get("path") or "")
        body = ""
        if row["kind"] == "skill" and path.is_file():
            body = _excerpt_file(path)
        elif row["kind"] == "plugin":
            body = _plugin_excerpt(home / str(row.get("path") or ""))
        if body:
            excerpts.append(f"<enabled_skill name=\"{row['name']}\">\n{body}\n</enabled_skill>")
    body = "\n".join(lines + [""] + excerpts).strip()
    if note and body:
        return note + "\n\n" + body
    return note or body


def compare_skill(home: Path, agent_id: str, item_id: str) -> dict[str, Any]:
    """Aggregate recorded turns that included a skill against turns that did not."""
    from hermes_swarm.usage_store import telemetry

    kind, name = _parse_id(item_id)
    rows = telemetry(home, agent=agent_id, limit=2000)
    with_skill: list[dict[str, Any]] = []
    without_skill: list[dict[str, Any]] = []
    for row in rows:
        raw = str(row.get("skills_snapshot") or "").strip()
        if not raw:
            continue
        try:
            enabled = set(json.loads(raw))
        except json.JSONDecodeError:
            continue
        target = with_skill if item_id in enabled or name in enabled else without_skill
        target.append(row)

    def pack(group: list[dict[str, Any]]) -> dict[str, Any]:
        turns = len(group)
        if not turns:
            return {"turns": 0, "prompt_tokens": 0, "completion_tokens": 0, "duration_ms": 0, "retries": 0, "http_503": 0}
        return {
            "turns": turns,
            "prompt_tokens": sum(int(item.get("prompt_tokens") or 0) for item in group),
            "completion_tokens": sum(int(item.get("completion_tokens") or 0) for item in group),
            "duration_ms": round(sum(float(item.get("duration_ms") or 0) for item in group) / turns, 1),
            "retries": sum(int(item.get("retries") or 0) for item in group),
            "http_503": sum(int(item.get("http_503") or 0) for item in group),
        }

    return {"agent": agent_id, "skill": item_id, "kind": kind, "with_skill": pack(with_skill), "without_skill": pack(without_skill)}


def _turns_path(home: Path) -> Path:
    return home / "swarm-bot" / "chat-turns.json"


def _turn_rows(home: Path) -> dict[str, dict[str, Any]]:
    path = _turns_path(home)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_turns(home: Path, rows: dict[str, dict[str, Any]]) -> None:
    path = _turns_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _prune_turns(rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    now = time.time()
    kept = {}
    for key, row in rows.items():
        if not isinstance(row, dict):
            continue
        age = now - float(row.get("started") or 0)
        pid = int(row.get("pid") or 0)
        if age > _TURN_STALE_SECONDS:
            continue
        if pid and not Path(f"/proc/{pid}").exists():
            continue
        kept[str(key)] = row
    return kept


@contextlib.contextmanager
def track_chat_turn(home: Path | None, agent_id: str) -> Iterator[None]:
    if home is None or not agent_id:
        yield
        return
    token = uuid.uuid4().hex[:12]
    path = _turns_path(home)
    with _file_lock(home / "swarm-bot" / "chat-turns.lock"):
        rows = _prune_turns(_turn_rows(home))
        rows[token] = {"pid": os.getpid(), "agent": agent_id, "started": time.time()}
        _write_turns(home, rows)
    try:
        yield
    finally:
        with _file_lock(home / "swarm-bot" / "chat-turns.lock"):
            rows = _turn_rows(home)
            rows.pop(token, None)
            _write_turns(home, _prune_turns(rows))


def chat_turn_is_live(home: Path | None) -> tuple[bool, str]:
    if home is None:
        return False, ""
    try:
        with _file_lock(home / "swarm-bot" / "chat-turns.lock"):
            rows = _prune_turns(_turn_rows(home))
            _write_turns(home, rows)
    except OSError:
        return False, ""
    if not rows:
        return False, ""
    agent = next(iter(rows.values())).get("agent") or "agent"
    return True, f"chat turn active for {agent}"
