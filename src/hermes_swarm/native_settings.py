"""Read and edit the Hermes profile files the panel already installs.

Skills, MCP servers, toolsets, memory, and cron live in the profile directory.
This module does not keep a second copy of that state.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from hermes_swarm.agent_models import public_agent_models
from hermes_swarm.config_guard import infer_home_and_agent, load_or_repair_config, safe_write_config
from hermes_swarm.paths import repo_root
from hermes_swarm.skills import enable_cached_skill, register_profile_skills

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,48}$")


class NativeSettingsError(ValueError):
    """A profile file cannot be changed."""


def profile_root(home: Path, agent_id: str) -> Path:
    if not _NAME.match(agent_id or ""):
        raise NativeSettingsError("agent id is invalid")
    root = (home / "profiles" / agent_id).resolve()
    base = (home / "profiles").resolve()
    if base != root.parent:
        raise NativeSettingsError("agent id is invalid")
    return root


def view(home: Path, agent_id: str) -> dict:
    root = profile_root(home, agent_id)
    config = _config(root)
    agent = config.get("agent") if isinstance(config.get("agent"), dict) else {}
    disabled = [str(item) for item in (agent.get("disabled_toolsets") or [])]
    enabled = _enabled_toolsets(config)
    memory = config.get("memory") if isinstance(config.get("memory"), dict) else {}
    return {
        "agent": agent_id,
        "skills": register_profile_skills(home, agent_id, repo_root() / "skills" / "manifest.yaml", repo_root()),
        "mcp": _mcp(root),
        "toolsets": {"enabled": enabled, "disabled": disabled},
        "memory_enabled": bool(memory.get("memory_enabled")),
        "cron": "desligado" if "cronjob" in disabled else "ligado",
        "models": public_agent_models(home, agent_id),
    }


def set_skill(home: Path, agent_id: str, name: str, enabled: bool) -> dict:
    folder = _skill_dir(home, agent_id, name)
    parked_folder = folder.with_name(f".{name}.disabled")
    live = folder / "SKILL.md"
    parked = folder / "SKILL.md.disabled"
    if enabled:
        if parked_folder.is_dir() and not folder.exists():
            parked_folder.rename(folder)
        elif parked.is_file() and not live.is_file():
            parked.rename(live)
        elif not live.is_file() and not enable_cached_skill(home, agent_id, name):
            raise NativeSettingsError(f"skill {name} not found")
    elif folder.is_symlink():
        if parked_folder.exists():
            parked_folder.unlink()
        folder.rename(parked_folder)
    elif live.is_file():
        live.rename(parked)
    return view(home, agent_id)


def add_mcp(home: Path, agent_id: str, name: str, url: str) -> dict:
    if not _NAME.match(name or ""):
        raise NativeSettingsError("mcp name is invalid")
    target = url.strip()
    if not target.startswith("https://") and not target.startswith("http://127.0.0.1"):
        raise NativeSettingsError("mcp url must be https")
    root = profile_root(home, agent_id)
    path = root / "mcp.json"
    raw = {}
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raw = {}
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[name] = {"url": target}
    raw["mcpServers"] = servers
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return view(home, agent_id)


def remove_mcp(home: Path, agent_id: str, name: str) -> dict:
    if not _NAME.match(name or ""):
        raise NativeSettingsError("mcp name is invalid")
    root = profile_root(home, agent_id)
    path = root / "mcp.json"
    if not path.is_file():
        return view(home, agent_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if isinstance(servers, dict):
        servers.pop(name, None)
        raw["mcpServers"] = servers
        path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return view(home, agent_id)


def set_memory(home: Path, agent_id: str, enabled: bool) -> dict:
    """Flip memory_enabled and leave the rest of config.yaml alone."""
    root = profile_root(home, agent_id)
    path = root / "config.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else "memory:\n  memory_enabled: false\n"
    value = "true" if enabled else "false"
    if re.search(r"memory_enabled:\s*(true|false)", text):
        text = re.sub(r"(memory_enabled:\s*)(true|false)", r"\1" + value, text, count=1)
    else:
        text = f"memory:\n  memory_enabled: {value}\n" + text
    safe_write_config(home, agent_id, path, text if text.endswith("\n") else text + "\n")
    return view(home, agent_id)


def set_toolset(home: Path, agent_id: str, name: str, enabled: bool) -> dict:
    """Toggle one name inside disabled_toolsets and leave the rest of the file alone."""
    if not _NAME.match(name or ""):
        raise NativeSettingsError("toolset name is invalid")
    root = profile_root(home, agent_id)
    path = root / "config.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else "agent:\n  disabled_toolsets: []\n"
    safe_write_config(home, agent_id, path, _toggle_disabled(text, name, enabled))
    return view(home, agent_id)


def _config(root: Path) -> dict:
    path = root / "config.yaml"
    if not path.is_file():
        return {}
    home, agent_id = infer_home_and_agent(path)
    loaded, _repair = load_or_repair_config(home, agent_id, path)
    return loaded if isinstance(loaded, dict) else {}


def _enabled_toolsets(config: dict) -> list[str]:
    return enabled_names_from_config(config)


def enabled_names_from_config(config: dict) -> list[str]:
    """Toolsets the profile can use: the live platform list minus disabled_toolsets."""
    platform = config.get("platform_toolsets")
    if not isinstance(platform, dict):
        return []
    names = platform.get("api_server")
    if not isinstance(names, list) or not names:
        names = platform.get("cli")
    if not isinstance(names, list):
        return []
    agent = config.get("agent") if isinstance(config.get("agent"), dict) else {}
    disabled = {str(item) for item in (agent.get("disabled_toolsets") or [])}
    seen: list[str] = []
    for item in names:
        name = str(item)
        if name and name not in disabled and name not in seen:
            seen.append(name)
    return seen


def enabled_toolset_names(home: Path, agent_id: str) -> list[str]:
    """Read the profile config. Does not change which tools are enabled."""
    if agent_id in {"", "general", "default"}:
        paths = [home / "profiles" / "general" / "config.yaml", home / "config.yaml"]
    else:
        paths = [home / "profiles" / agent_id / "config.yaml"]
    for path in paths:
        if path.is_file():
            return enabled_names_from_config(_config(path.parent))
    return []


def toolset_context(home: Path, agent_id: str) -> str:
    """Tell the model only the tools this profile actually has."""
    from hermes_swarm.hermes_skills import is_captain

    if not agent_id or is_captain(agent_id):
        return ""
    if agent_id in {"general", "default"}:
        exists = (home / "profiles" / "general" / "config.yaml").is_file() or (home / "config.yaml").is_file()
    else:
        exists = (home / "profiles" / agent_id / "config.yaml").is_file()
    if not exists:
        return ""
    names = enabled_toolset_names(home, agent_id)
    listed = ", ".join(names) if names else "none"
    return (
        "<profile_tools>\n"
        f"Tools enabled for this profile: {listed}.\n"
        "These are the only tools you have. Do not claim you can use a terminal, click in a real browser, "
        "run subagents, or schedule cron unless terminal, computer_use, delegation, or cronjob is in that list.\n"
        "</profile_tools>"
    )


def _mcp(root: Path) -> list[dict]:
    path = root / "mcp.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return []
    rows = []
    for name, spec in servers.items():
        url = ""
        if isinstance(spec, dict):
            url = str(spec.get("url") or spec.get("command") or "")
        rows.append({"name": str(name), "url": url, "status": "no perfil"})
    return rows


def _toggle_disabled(text: str, name: str, enabled: bool) -> str:
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line.strip() == "disabled_toolsets:" or line.strip().startswith("disabled_toolsets:")), None)
    if start is None:
        lines.extend(["", "agent:", "  disabled_toolsets:", f"    - {name}"])
        return "\n".join(lines).rstrip() + "\n"
    inline = lines[start].split(":", 1)[1].strip()
    end = start + 1
    items: list[str] = []
    if inline and inline != "[]":
        items = [part.strip().strip("'\"") for part in inline.strip("[]").split(",") if part.strip()]
    else:
        while end < len(lines) and lines[end].startswith("    - "):
            items.append(lines[end].split("-", 1)[1].strip())
            end += 1
    if enabled:
        items = [item for item in items if item != name]
    elif name not in items:
        items.append(name)
    indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
    block = [f"{indent}disabled_toolsets:"] + [f"{indent}  - {item}" for item in items]
    if not items:
        block = [f"{indent}disabled_toolsets: []"]
    lines = lines[:start] + block + lines[end:]
    return "\n".join(lines).rstrip() + "\n"


def _skill_dir(home: Path, agent_id: str, name: str) -> Path:
    if not _NAME.match(name or ""):
        raise NativeSettingsError("skill name is invalid")
    root = profile_root(home, agent_id)
    folder = root / "skills" / name
    if folder.parent != root / "skills":
        raise NativeSettingsError("skill name is invalid")
    return folder
