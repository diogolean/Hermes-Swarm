"""Write per-agent connection grants into Hermes profile files.

An account is connected once, in the catalog and the encrypted token store.
Each non-captain profile receives the server only when that agent is on the
connection's agent list and the connection is enabled.

Remote MCP (``url``) and pinned stdio commands are written into ``mcp_servers``
so Hermes can start them. REST and policy rows are recorded beside the profile
in ``herdz-grants.json`` — they are not MCP processes, and putting them in
``mcp_servers`` would make the gateway dial a normal HTTPS API. A future
official MCP (Notion, Linear, Cloudflare, and the rest) registers another
spec function and uses this same sync.

Changing a profile's tools does not restart the gateway. The panel records
that a restart is needed and leaves the process alone.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.hermes_skills import HermesSkillError, config_path, is_captain

RESTART_NOTE = (
    "Restart needed. Profile tools changed. Restart the Hermes gateway before agents can use them. "
    "The panel does not restart the gateway."
)
_SLUG = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
SpecWriter = Callable[[Any], dict[str, Any] | None]


def _remote_spec(connection: Any) -> dict[str, Any] | None:
    if getattr(connection, "transport", "") != "remote":
        return None
    url = str(getattr(connection, "target", "") or "").strip()
    if not url.startswith("https://") or any(char in url for char in "\r\n"):
        return None
    return {"url": url}


def _stdio_spec(connection: Any) -> dict[str, Any] | None:
    if getattr(connection, "transport", "") != "stdio":
        return None
    command = [str(part) for part in (getattr(connection, "command", None) or [])]
    if not command or command[0] not in {"npx", "uvx"}:
        return None
    if any(any(char in part for char in "\r\n") for part in command):
        return None
    return {"command": command[0], "args": command[1:]}


SPEC_WRITERS: list[SpecWriter] = [_remote_spec, _stdio_spec]


def register_spec_writer(writer: SpecWriter) -> None:
    """Plug in another connection type that Hermes can start as MCP."""
    SPEC_WRITERS.append(writer)


def spec_for(connection: Any) -> dict[str, Any] | None:
    if getattr(connection, "id", "") == "gmail":
        return None
    for writer in SPEC_WRITERS:
        spec = writer(connection)
        if spec:
            return spec
    return None


def sync_connection(home: Path, connection: Any) -> bool:
    """Update every non-captain profile. True when a file changed."""
    ident = str(getattr(connection, "id", "") or "").strip()
    if ident == "gmail" or not _SLUG.fullmatch(ident):
        raise ValueError("connection id is invalid for a profile grant")
    agents = _granted_agents(connection)
    enabled = bool(getattr(connection, "enabled", False)) and bool(agents)
    spec = spec_for(connection) if enabled else None
    changed = False
    for profile, path in _profile_configs(home):
        allow = enabled and profile in agents and spec is not None
        changed = _write_config(path, ident, spec if allow else None) or changed
        changed = _write_mcp_json(path.parent / "mcp.json", ident, spec if allow else None) or changed
        changed = _write_side_grant(path.parent / "herdz-grants.json", ident, connection, profile in agents and bool(getattr(connection, "enabled", False))) or changed
    return changed


def _granted_agents(connection: Any) -> list[str]:
    chosen: list[str] = []
    for agent in getattr(connection, "agents", None) or []:
        name = str(agent).strip()
        if is_captain(name):
            raise ValueError("captain profiles do not receive connections")
        if not _SLUG.fullmatch(name):
            raise ValueError("agent id is invalid")
        if name not in chosen:
            chosen.append(name)
    return chosen


def _profile_configs(home: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    general = home / "config.yaml"
    if general.is_file():
        found.append(("general", general))
    folder = home / "profiles"
    if not folder.is_dir():
        return found
    for path in sorted(folder.iterdir()):
        if not path.is_dir() or path.name.startswith("."):
            continue
        if is_captain(path.name):
            continue
        config = path / "config.yaml"
        if config.is_file():
            found.append((path.name, config))
    return found


def _markers(ident: str) -> tuple[str, str]:
    return f"# herdz-grant:{ident}: begin", f"# herdz-grant:{ident}: end"


def _write_config(path: Path, ident: str, spec: dict[str, Any] | None) -> bool:
    try:
        if is_captain(path.parent.name):
            return False
    except Exception:
        return False
    original = path.read_text(encoding="utf-8") if path.is_file() else ""
    text = original if original.endswith("\n") or not original else original + "\n"
    begin, end = _markers(ident)
    text = re.sub(rf"(?ms)^{re.escape(begin)}\n.*?^{re.escape(end)}\n?", "", text)
    if spec is not None:
        block = _yaml_block(ident, spec, begin, end)
        text = _insert_mcp(text, block)
    text = _collapse_empty_mcp(text)
    if text == (original if original.endswith("\n") or not original else original + "\n"):
        return False
    from hermes_swarm.config_guard import infer_home_and_agent, safe_write_config
    inferred_home, inferred_agent = infer_home_and_agent(path)
    safe_write_config(inferred_home, inferred_agent, path, text, mode=0o600)
    return True


def _yaml_block(ident: str, spec: dict[str, Any], begin: str, end: str) -> str:
    lines = [begin, f"  {ident}:"]
    if spec.get("command"):
        lines.append(f"    command: {spec['command']}")
        args = spec.get("args") or []
        if args:
            lines.append("    args:")
            for part in args:
                lines.append(f"      - {_yaml_scalar(str(part))}")
    if spec.get("url"):
        lines.append(f"    url: {_yaml_scalar(str(spec['url']))}")
    lines.append("    enabled: true")
    lines.append(end)
    return "\n".join(lines)


def _yaml_scalar(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:@+-]+", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _insert_mcp(text: str, block: str) -> str:
    if re.search(r"(?m)^mcp_servers:\s*\{\}\s*$", text):
        return re.sub(r"(?m)^mcp_servers:\s*\{\}\s*$", "mcp_servers:\n" + block, text, count=1)
    match = re.search(r"(?m)^mcp_servers:\s*$", text)
    if match:
        return text[: match.end()] + "\n" + block + text[match.end() :]
    return text.rstrip() + "\n\nmcp_servers:\n" + block + "\n"


def _collapse_empty_mcp(text: str) -> str:
    lines = text.splitlines()
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.strip() == "mcp_servers:":
            nxt = index + 1
            while nxt < len(lines) and lines[nxt].strip() == "":
                nxt += 1
            if nxt >= len(lines) or (lines[nxt] and not lines[nxt].startswith((" ", "\t", "#"))):
                kept.append("mcp_servers: {}")
                index = nxt
                continue
        kept.append(line)
        index += 1
    body = "\n".join(kept).rstrip() + "\n"
    return body


def _write_mcp_json(path: Path, ident: str, spec: dict[str, Any] | None) -> bool:
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if spec is None:
        if ident not in servers and path.is_file():
            return False
        servers.pop(ident, None)
    else:
        entry: dict[str, Any] = {}
        if spec.get("command"):
            entry["command"] = spec["command"]
            entry["args"] = list(spec.get("args") or [])
        if spec.get("url"):
            entry["url"] = spec["url"]
        servers[ident] = entry
    if servers == raw.get("mcpServers") and path.is_file():
        return False
    raw["mcpServers"] = servers
    if not path.parent.is_dir():
        return False
    _write(path, json.dumps(raw, indent=2) + "\n", 0o600)
    return True


def _write_side_grant(path: Path, ident: str, connection: Any, enabled: bool) -> bool:
    """Record every type, including REST, without asking Hermes to launch it."""
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded
    if not enabled:
        if ident not in raw:
            return False
        raw.pop(ident, None)
    else:
        raw[ident] = {
            "transport": str(getattr(connection, "transport", "") or ""),
            "target": str(getattr(connection, "target", "") or ""),
            "enabled": True,
        }
        if _secret_values(raw[ident]["target"]):
            return False
    if not path.parent.is_dir():
        return False
    encoded = json.dumps(raw, indent=2) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == encoded:
        return False
    _write(path, encoded, 0o600)
    return True


def _secret_values(text: str) -> bool:
    lowered = text.lower()
    return "://" in text and "@" in text or any(marker in lowered for marker in ("bearer ", "sk-", "api_key="))


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    os.chmod(path, mode)


def _restart_path(home: Path) -> Path:
    return home / "swarm-bot" / "gateway-restart.json"


def mark_restart(home: Path) -> None:
    path = _restart_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"needed": True, "reason": RESTART_NOTE}) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def clear_restart(home: Path) -> None:
    path = _restart_path(home)
    if not path.is_file():
        return
    path.write_text(json.dumps({"needed": False, "reason": ""}) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def restart_view(home: Path | None) -> dict[str, Any]:
    if home is None:
        return {"restart_needed": False, "restart_reason": ""}
    path = _restart_path(home)
    if not path.is_file():
        return {"restart_needed": False, "restart_reason": ""}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"restart_needed": False, "restart_reason": ""}
    if not isinstance(loaded, dict) or not loaded.get("needed"):
        return {"restart_needed": False, "restart_reason": ""}
    return {"restart_needed": True, "restart_reason": RESTART_NOTE}


def profile_config(home: Path, agent: str) -> Path | None:
    try:
        path = config_path(home, agent)
    except HermesSkillError:
        return None
    return path
