"""Named API and SSH connections. Secrets are stored, never returned."""

from __future__ import annotations

import json
import os
import re
import textwrap
from pathlib import Path

_ID = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,48}$")


class LinkError(ValueError):
    """A public connection-store failure. The message has no secret."""


_OPENSSH_BEGIN = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
_OPENSSH_END = "-----END " + "OPENSSH PRIVATE KEY-----"


def normalize_ssh_private_key(value: str) -> str:
    """Restore OpenSSH armor when only the key body was pasted. Never logs the key."""
    text = (value or "").strip()
    if not text:
        return ""
    if text.upper().startswith("SHA256:"):
        raise LinkError("Paste the private key, not the fingerprint.")
    if _OPENSSH_BEGIN in text and _OPENSSH_END in text:
        return text + ("\n" if not text.endswith("\n") else "")
    compact = "".join(text.split())
    if len(compact) >= 80 and re.fullmatch(r"[A-Za-z0-9+/=]+", compact):
        body = "\n".join(textwrap.wrap(compact, 70))
        return f"{_OPENSSH_BEGIN}\n{body}\n{_OPENSSH_END}\n"
    return value


def store_path(home: Path) -> Path:
    return Path(home) / "link-store" / "link-store.json"


def legacy_store_path(home: Path) -> Path:
    return Path(home) / "secrets" / "link-store.json"


def _read_path(home: Path) -> Path:
    path = store_path(home)
    if path.is_file():
        return path
    return legacy_store_path(home)


def load_store(home: Path) -> dict:
    path = _read_path(home)
    if not path.is_file():
        return {"apis": [], "ssh": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"apis": [], "ssh": []}
    if not isinstance(data, dict):
        return {"apis": [], "ssh": []}
    return {
        "apis": [row for row in data.get("apis") or [] if isinstance(row, dict)],
        "ssh": [row for row in data.get("ssh") or [] if isinstance(row, dict)],
    }


def public_store(home: Path) -> dict:
    data = load_store(home)
    return {
        "apis": [_public_api(row) for row in data["apis"]],
        "ssh": [_public_ssh(row) for row in data["ssh"]],
    }


def save_api(home: Path, *, ident: str, name: str, key: str, agents: list[str] | None = None, grant_agent: str = "") -> dict:
    ident = _ident(ident or name)
    data = load_store(home)
    row = _find(data["apis"], ident) or {"id": ident, "agents": []}
    row["name"] = (name or ident).strip()[:80]
    if key.strip():
        row["key"] = key.strip()
    if not row.get("key"):
        raise LinkError("an API key is required")
    if agents is not None:
        row["agents"] = _agents(agents)
    row["agents"] = _grant(row.get("agents") or [], grant_agent)
    data["apis"] = [item for item in data["apis"] if item.get("id") != ident] + [row]
    _write(home, data)
    return _public_api(row)


def save_ssh(home: Path, payload: dict) -> dict:
    ident = _ident(str(payload.get("id") or payload.get("label") or payload.get("name") or ""))
    data = load_store(home)
    row = _find(data["ssh"], ident) or {"id": ident, "agents": []}
    row["label"] = str(payload.get("label") or payload.get("name") or ident).strip()[:80]
    row["host"] = str(payload.get("host") or row.get("host") or "").strip()[:200]
    row["username"] = str(payload.get("username") or row.get("username") or "").strip()[:80]
    raw_port = payload.get("port")
    if raw_port not in (None, ""):
        try:
            row["port"] = int(raw_port)
        except (TypeError, ValueError) as exc:
            raise LinkError("port is invalid") from exc
    elif not row.get("port"):
        row["port"] = 0
    private_key = str(payload.get("private_key") or "")
    password = str(payload.get("password") or "")
    if private_key.strip():
        row["private_key"] = normalize_ssh_private_key(private_key)
    if password.strip():
        row["password"] = password
    if not row.get("private_key") and not row.get("password"):
        raise LinkError("a private key or password is required")
    row["pod_id"] = str(payload.get("pod_id") or row.get("pod_id") or "").strip()[:80]
    row["loras_dir"] = str(payload.get("loras_dir") or row.get("loras_dir") or "/workspace/ComfyUI/models/loras").strip()[:200]
    if "agents" in payload and isinstance(payload.get("agents"), list):
        row["agents"] = _agents(payload["agents"])
    row["agents"] = _grant(row.get("agents") or [], str(payload.get("grant_agent") or payload.get("agent") or ""))
    data["ssh"] = [item for item in data["ssh"] if item.get("id") != ident] + [row]
    _write(home, data)
    return _public_ssh(row)


def delete_link(home: Path, kind: str, ident: str) -> None:
    data = load_store(home)
    bucket = "apis" if kind == "api" else "ssh" if kind == "ssh" else ""
    if not bucket:
        raise LinkError("unknown connection type")
    data[bucket] = [row for row in data[bucket] if row.get("id") != ident]
    _write(home, data)


def set_grant(home: Path, kind: str, ident: str, agent: str, enabled: bool) -> dict:
    if _captain(agent):
        raise LinkError("that agent is not available")
    data = load_store(home)
    bucket = "apis" if kind == "api" else "ssh" if kind == "ssh" else ""
    row = _find(data.get(bucket) or [], ident) if bucket else None
    if row is None:
        raise LinkError("connection not found")
    agents = [item for item in row.get("agents") or [] if item != agent and not _captain(str(item))]
    if enabled:
        agents.append(agent)
    row["agents"] = agents
    _write(home, data)
    return public_store(home)


def secret_for(home: Path, kind: str, ident: str, agent: str) -> dict:
    """Return the stored secret for a granted agent. Callers must not log it."""
    if _captain(agent):
        raise LinkError("that agent is not available")
    data = load_store(home)
    bucket = "apis" if kind == "api" else "ssh"
    row = _find(data[bucket], ident)
    if row is None or agent not in (row.get("agents") or []):
        raise LinkError("connection is not granted to this agent")
    return row


def granted_ssh(home: Path, agent: str) -> dict | None:
    for row in load_store(home)["ssh"]:
        if agent in (row.get("agents") or []) and not _captain(agent):
            return row
    return None


def granted_api(home: Path, agent: str, ident: str) -> str:
    row = _find(load_store(home)["apis"], ident)
    if row is None or agent not in (row.get("agents") or []):
        return ""
    return str(row.get("key") or "")


def granted_api_named(home: Path, agent: str, needle: str) -> str:
    """Exact id first, then the first granted API whose id or name contains needle."""
    exact = granted_api(home, agent, needle)
    if exact:
        return exact
    folded = (needle or "").strip().lower()
    if not folded or _captain(agent):
        return ""
    for row in load_store(home)["apis"]:
        if agent not in (row.get("agents") or []):
            continue
        blob = f"{row.get('id') or ''} {row.get('name') or ''}".lower()
        if folded in blob:
            return str(row.get("key") or "")
    return ""


def _public_api(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or row.get("id") or ""),
        "saved": bool(row.get("key")),
        "agents": [str(item) for item in row.get("agents") or [] if not _captain(str(item))],
    }


def _public_ssh(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "label": str(row.get("label") or row.get("id") or ""),
        "host": str(row.get("host") or ""),
        "port": int(row.get("port") or 0),
        "username": str(row.get("username") or ""),
        "pod_id": str(row.get("pod_id") or ""),
        "loras_dir": str(row.get("loras_dir") or "/workspace/ComfyUI/models/loras"),
        "saved": bool(row.get("private_key") or row.get("password")),
        "agents": [str(item) for item in row.get("agents") or [] if not _captain(str(item))],
    }


def _write(home: Path, data: dict) -> None:
    path = store_path(home)
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, path)
    path.chmod(0o600)
    _own_store(home, folder, path)


def _own_store(home: Path, folder: Path, path: Path) -> None:
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    profiles = Path(home) / "profiles"
    if not profiles.is_dir():
        return
    uid, gid = 10000, 10000
    try:
        for child in sorted(profiles.iterdir()):
            if child.is_dir() and child.stat().st_uid != 0:
                uid, gid = child.stat().st_uid, child.stat().st_gid
                break
    except OSError:
        pass
    try:
        os.chown(folder, uid, gid)
        os.chown(path, uid, gid)
    except OSError:
        pass


def _find(rows: list, ident: str) -> dict | None:
    for row in rows:
        if row.get("id") == ident:
            return row
    return None


def _ident(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    if not _ID.fullmatch(text):
        raise LinkError("name must be a short id")
    return text


def _grant(agents: list, agent: str) -> list[str]:
    found = _agents(list(agents or []))
    name = (agent or "").strip()
    if name and not _captain(name) and _AGENT.fullmatch(name) and name not in found:
        found.append(name)
    return found


def _agents(values: list) -> list[str]:
    found = []
    for item in values:
        name = str(item).strip()
        if _AGENT.fullmatch(name) and not _captain(name) and name not in found:
            found.append(name)
    return found


def _captain(agent: str) -> bool:
    try:
        from hermes_swarm.hermes_skills import is_captain
    except ImportError:
        folded = (agent or "").lower()
        return "captain" in folded or "first-mate" in folded or "firstmate" in folded
    return is_captain(agent)
