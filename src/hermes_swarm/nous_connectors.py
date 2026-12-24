"""Nous hosted connectors for the Apps tab.

``hermes connectors list`` is the catalog. Connect is non-interactive: the
panel starts the command, shows the URL it prints, and polls until the app
is connected or the 10-minute link expires.

Hermes 0.23.6 keeps one Nous identity for every profile
(``shared/nous_auth.json``). It cannot hide one app from one agent while
leaving another app on. The per-agent switch therefore turns the whole
``connections`` toolset off for that profile when the agent has no Nous apps,
and on when it has any. That is the only enforcement the gateway provides.
"""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.hermes_skills import is_captain

CACHE_NAME = "nous-connectors.json"
GRANT_NAME = "nous-grants.json"
LINK_TTL = 600
LIST_TTL = 3600
_SLUG = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
_URL = re.compile(r"https://[^\s\"']+")
SCOPE_NOTE = (
    "Hermes shares one Nous account across profiles. "
    "This switch turns the connections toolset on or off for this agent. "
    "It cannot hide one app and leave another on."
)


class NousError(ValueError):
    pass


def _cache_path(home: Path) -> Path:
    return home / "swarm-bot" / CACHE_NAME


def _grant_path(home: Path) -> Path:
    return home / "swarm-bot" / GRANT_NAME


def connector_status(text: str) -> str:
    """Map a Hermes status phrase. ``not connected`` is not ``connected``."""
    folded = " ".join(str(text or "").lower().split())
    if folded == "connected":
        return "connected"
    if folded in {"not connected", "disconnected"}:
        return "disconnected"
    return "unknown"


def _split_status(parts: list[str]) -> tuple[str, str]:
    lower = [part.lower() for part in parts]
    if len(lower) >= 3 and lower[-2:] == ["not", "connected"]:
        title = " ".join(parts[1:-2]).strip()
        return "disconnected", title
    if len(lower) >= 2 and lower[-1] == "connected" and lower[-2] != "not":
        title = " ".join(parts[1:-1]).strip()
        return "connected", title
    if len(lower) >= 2 and lower[-1] == "disconnected":
        title = " ".join(parts[1:-1]).strip()
        return "disconnected", title
    return "unknown", " ".join(parts[1:]).strip()


def parse_list(text: str) -> list[dict[str, str]]:
    """Read ``hermes connectors list`` text or JSON. Secrets are not expected."""
    raw = (text or "").strip()
    if not raw:
        return []
    if raw.startswith("[") or raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        rows = payload.get("connectors") if isinstance(payload, dict) else payload
        found = []
        if isinstance(rows, list):
            for item in rows:
                if not isinstance(item, dict):
                    continue
                slug = str(item.get("slug") or item.get("id") or item.get("name") or "").strip().lower()
                if not _SLUG.fullmatch(slug) or is_captain(slug):
                    continue
                status = connector_status(str(item.get("status") or item.get("state") or ""))
                found.append({"id": slug, "title": str(item.get("title") or item.get("name") or slug), "status": status})
        return found
    found = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0].lower() in {"slug", "name", "app"}:
            continue
        slug = parts[0].strip().lower()
        if not _SLUG.fullmatch(slug) or is_captain(slug):
            continue
        status, title = _split_status(parts)
        found.append({"id": slug, "title": title or slug, "status": status})
    return found


def load_cache(home: Path, *, max_age: float = LIST_TTL) -> list[dict[str, str]] | None:
    path = _cache_path(home)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        age = time.time() - path.stat().st_mtime
    except (OSError, json.JSONDecodeError):
        return None
    if age > max_age or not isinstance(payload, dict):
        return None
    apps = payload.get("apps")
    return [item for item in apps if isinstance(item, dict)] if isinstance(apps, list) else None


def save_cache(home: Path, apps: list[dict[str, str]]) -> None:
    """Write the catalog. The panel runs as root; Hermes on the host is uid 10000."""
    path = _cache_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"apps": apps}, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o644)
    _own_for_hermes(path)


def _own_for_hermes(path: Path) -> None:
    try:
        if os.geteuid() != 0:
            return
    except AttributeError:
        return
    uid = int(os.environ.get("HERMES_FILE_UID", "10000"))
    gid = int(os.environ.get("HERMES_FILE_GID", "10000"))
    try:
        os.chown(path, uid, gid)
    except OSError:
        return


def connector_argv(action: str, app: str = "") -> list[str]:
    """The gateway command. No TTY flags: connect must be headless."""
    if app and (not _SLUG.fullmatch(app) or is_captain(app)):
        raise NousError("unknown app")
    container = os.environ.get("HERDZ_GATEWAY_CONTAINER", "hermes-swarm-gateway-1")
    base = ["docker", "exec", "-u", "10000", container, "hermes", "connectors", action]
    if app:
        base.append(app)
    if os.environ.get("HERDZ_CONNECTORS_LOCAL") == "1":
        local = ["hermes", "connectors", action]
        if app:
            local.append(app)
        return local
    return base


def run_command(args: list[str], timeout: float = 25) -> str:
    """Run a connector command. The output is returned; it is not logged."""
    if os.environ.get("HERDZ_CONNECTORS_RUNNER") == "skip":
        raise NousError("hermes connectors is not available")
    try:
        completed = subprocess.run(args, check=False, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise NousError("hermes connectors is not available") from exc
    except subprocess.TimeoutExpired as exc:
        text = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + ((exc.stderr or "") if isinstance(exc.stderr, str) else "")
        if _URL.search(text):
            return text
        raise NousError("The connect command timed out before printing a URL.") from exc
    return (completed.stdout or "") + (completed.stderr or "")


def extract_url(text: str) -> str:
    match = _URL.search(text or "")
    if not match:
        raise NousError("The connect command did not print a URL.")
    return match.group(0).rstrip(").,")


def list_apps(home: Path, runner: Callable[[list[str]], str] | None = None, *, refresh: bool = False) -> list[dict[str, str]]:
    if not refresh:
        cached = load_cache(home)
        if cached is not None:
            return cached
    if runner is None:
        cached = load_cache(home, max_age=10**9)
        if cached is not None:
            return cached
        raise NousError("hermes connectors is not available")
    apps = parse_list(runner(connector_argv("list")))
    save_cache(home, apps)
    return apps


def load_grants(home: Path) -> dict[str, list[str]]:
    path = _grant_path(home)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    grants = payload.get("grants") if isinstance(payload, dict) else None
    if not isinstance(grants, dict):
        return {}
    clean: dict[str, list[str]] = {}
    for app, agents in grants.items():
        if not _SLUG.fullmatch(str(app)) or is_captain(str(app)):
            continue
        names = []
        for agent in agents or []:
            name = str(agent)
            if is_captain(name) or not _SLUG.fullmatch(name):
                continue
            names.append(name)
        clean[str(app)] = names
    return clean


def save_grants(home: Path, grants: dict[str, list[str]]) -> None:
    path = _grant_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"grants": grants}, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def set_grant(home: Path, app: str, agent: str, enabled: bool) -> dict[str, list[str]]:
    if not _SLUG.fullmatch(app) or is_captain(app) or is_captain(agent) or not _SLUG.fullmatch(agent):
        raise NousError("captain profiles do not receive connectors")
    grants = load_grants(home)
    current = [name for name in grants.get(app, []) if name != agent]
    if enabled:
        current.append(agent)
    if current:
        grants[app] = current
    else:
        grants.pop(app, None)
    save_grants(home, grants)
    _sync_toolset(home, agent, any(agent in names for names in grants.values()))
    return grants


def _sync_toolset(home: Path, agent: str, enabled: bool) -> None:
    path = home / "config.yaml" if agent == "general" else home / "profiles" / agent / "config.yaml"
    if is_captain(agent) or "captain-first-mate" in path.parts or not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    updated = _set_connections_toolset(text, enabled)
    if updated != text:
        path.write_text(updated, encoding="utf-8")


def _set_connections_toolset(text: str, enabled: bool) -> str:
    """Add or remove ``connections`` from ``agent.disabled_toolsets`` without rewriting the file."""
    lines = text.splitlines(keepends=True)
    start = None
    for index, line in enumerate(lines):
        if line.startswith("  disabled_toolsets:"):
            start = index
            break
    if start is None:
        if enabled:
            return text
        block = "  disabled_toolsets:\n    - connections\n"
        lines = text.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if line.startswith("agent:"):
                lines.insert(index + 1, block)
                return "".join(lines)
        return text.rstrip() + "\n\nagent:\n" + block
    end = start + 1
    while end < len(lines) and (lines[end].startswith("    - ") or not lines[end].strip()):
        end += 1
    has = any(lines[index].strip() == "- connections" for index in range(start + 1, end))
    if enabled and has:
        lines = [line for index, line in enumerate(lines) if not (start < index < end and line.strip() == "- connections")]
    elif not enabled and not has:
        lines.insert(end, "    - connections\n")
    return "".join(lines)


_PENDING: dict[str, float] = {}
_PROCS: dict[str, subprocess.Popen] = {}


def read_portal_url(proc: subprocess.Popen, timeout: float = 20) -> str:
    """Read stdout until the Nous URL appears. Do not wait for the process to exit."""
    stream = proc.stdout
    if stream is None:
        raise NousError("The connect command did not print a URL.")
    deadline = time.time() + timeout
    chunks: list[str] = []
    while time.time() < deadline:
        ready, _, _ = select.select([stream], [], [], 0.2)
        if not ready:
            if proc.poll() is not None:
                break
            continue
        piece = os.read(stream.fileno(), 4096)
        if not piece:
            if proc.poll() is not None:
                break
            continue
        chunks.append(piece.decode("utf-8", "replace"))
        if _URL.search("".join(chunks)):
            return extract_url("".join(chunks))
    raise NousError("The connect command did not print a URL.")


def _watch_connect(app: str, proc: subprocess.Popen, deadline: float) -> None:
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.5)
    if proc.poll() is None:
        proc.kill()
    _PENDING.pop(app, None)
    _PROCS.pop(app, None)


def _start_connect_process(app: str) -> dict[str, Any]:
    if os.environ.get("HERDZ_CONNECTORS_RUNNER") == "skip":
        raise NousError("hermes connectors is not available")
    previous = _PROCS.get(app)
    if previous is not None and previous.poll() is None:
        previous.kill()
    proc = subprocess.Popen(
        connector_argv("connect", app),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        url = read_portal_url(proc)
    except Exception:
        if proc.poll() is None:
            proc.kill()
        raise
    deadline = time.time() + LINK_TTL
    _PENDING[app] = deadline
    _PROCS[app] = proc
    threading.Thread(target=_watch_connect, args=(app, proc, deadline), daemon=True).start()
    return {"url": url, "expires_in": LINK_TTL, "app": app}


def begin_connect(home: Path, app: str, runner: Callable[[list[str]], str] | None = None) -> dict[str, Any]:
    if not _SLUG.fullmatch(app) or is_captain(app):
        raise NousError("unknown app")
    if runner is None:
        return _start_connect_process(app)
    text = runner(connector_argv("connect", app))
    url = extract_url(text)
    _PENDING[app] = time.time() + LINK_TTL
    return {"url": url, "expires_in": LINK_TTL, "app": app}


def connect_status(home: Path, app: str, runner: Callable[[list[str]], str] | None = None) -> dict[str, Any]:
    if not _SLUG.fullmatch(app) or is_captain(app):
        raise NousError("unknown app")
    apps = list_apps(home, runner, refresh=runner is not None)
    row = next((item for item in apps if item.get("id") == app), None)
    if row and row.get("status") == "connected":
        _stop_connect(app)
        return {"status": "connected", "app": app}
    deadline = _PENDING.get(app)
    if deadline is not None and time.time() > deadline:
        _stop_connect(app)
        return {"status": "expired", "app": app}
    remaining = int(deadline - time.time()) if deadline else LINK_TTL
    return {"status": "pending", "app": app, "expires_in": max(0, remaining)}


def _stop_connect(app: str) -> None:
    _PENDING.pop(app, None)
    proc = _PROCS.pop(app, None)
    if proc is not None and proc.poll() is None:
        proc.kill()


def disconnect_app(home: Path, app: str, runner: Callable[[list[str]], str] | None = None) -> None:
    if not _SLUG.fullmatch(app) or is_captain(app):
        raise NousError("unknown app")
    if runner is None and os.environ.get("HERDZ_CONNECTORS_RUNNER") == "skip":
        raise NousError("hermes connectors is not available")
    (runner or run_command)(connector_argv("disconnect", app))
    apps = load_cache(home, max_age=10**9) or []
    for item in apps:
        if item.get("id") == app:
            item["status"] = "disconnected"
    if apps:
        save_cache(home, apps)


HIDDEN_GOOGLE_APPS = frozenset(
    {
        "gmail",
        "googledrive",
    }
)


def public_apps(home: Path, agent: str, apps: list[dict[str, str]]) -> dict[str, Any]:
    grants = load_grants(home)
    rows = []
    for app in apps:
        ident = str(app.get("id") or "")
        if not ident or is_captain(ident) or ident.lower() in HIDDEN_GOOGLE_APPS:
            continue
        rows.append(
            {
                "id": ident,
                "title": app.get("title") or ident,
                "status": app.get("status") or "disconnected",
                "enabled": agent in grants.get(ident, []),
            }
        )
    return {"apps": rows, "scope": "toolset", "limitation": SCOPE_NOTE}
