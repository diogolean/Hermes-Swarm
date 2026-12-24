"""Local Gmail tools for Hermes profiles.

Hermes starts ``python3 /opt/data/bin/herdz-gmail-mcp``. That process only
forwards stdio to a socket the panel owns. The panel reads the encrypted
token store, refreshes the access token, and calls the Gmail API. Send and
delete go through the connection catalog's approval check.

``/srv/hermes`` is mounted at ``/opt/data`` in the gateway container, so the
config path is the container path. The first time a profile gains this server,
and any time a new profile is added, the Hermes gateway has to be restarted
so it spawns the process. Disconnect, reconnect, and token refresh do not.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import threading
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request

from hermes_swarm.connections import Catalog, ConnectionError, needs_approval
from hermes_swarm.gmail_connect import (
    ACCOUNT_KEY,
    GmailReconnect,
    account_is_connected,
    account_record,
    ensure_fresh,
)
from hermes_swarm.hermes_skills import HermesSkillError, config_path, is_captain
from hermes_swarm.oauth_dcr import TokenStore
from hermes_swarm.paths import repo_root

BRIDGE_CONTAINER = "/opt/data/bin/herdz-gmail-mcp"
SOCKET_NAME = "gmail-mcp.sock"
BEGIN = "# herdz-gmail: begin"
END = "# herdz-gmail: end"
_SLUG = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_GMAIL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_API = "https://gmail.googleapis.com/gmail/v1/users/me"

_READ_SCOPE_MARKERS = ("gmail.readonly", "gmail.modify", "gmail.metadata", "gmail.labels")
_SCOPE_MESSAGE = (
    "This Gmail connection cannot read inbox counts. HERDZ will not ask for a new permission."
)

TOOLS = (
    {
        "name": "gmail_search",
        "description": (
            "List Gmail messages for the connected account. Read-only. "
            "Pages with nextPageToken up to limit (default 1000, max 5000) and returns from, subject, and date. "
            "truncated is true when a further page was left unread. "
            "resultSizeEstimate is an estimate and may be capped. It is not an exact count. "
            "Use gmail_count for INBOX totals."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": True,
    },
    {
        "name": "gmail_count",
        "description": (
            "Return INBOX messagesTotal and messagesUnread for the connected account. "
            "Read-only. Uses the current Gmail permission and does not ask for a new one."
        ),
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "approval": "",
        "read_only": True,
    },
    {
        "name": "gmail_read",
        "description": (
            "Read one Gmail message: from, to, subject, date, message id, and text body. "
            "Read-only. The default text is the first 6000 characters. "
            "Set full to true for the whole body, or offset and limit to page it."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "full": {"type": "boolean"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": True,
    },
    {
        "name": "gmail_draft",
        "description": "Create a Gmail draft. This does not send it.",
        "schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": False,
    },
    {
        "name": "gmail_send",
        "description": "Send an email. HERDZ asks the owner to approve this send before it is delivered.",
        "schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
        "approval": "send",
        "read_only": False,
    },
    {
        "name": "gmail_trash",
        "description": "Move one Gmail message to the trash. HERDZ asks the owner to approve this delete first.",
        "schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        "approval": "delete",
        "read_only": False,
    },
    {
        "name": "gmail_attachments",
        "description": (
            "List attachments on one Gmail message, or download them into the run artifacts folder. "
            "Read-only. Does not ask for a new Gmail permission."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "download": {"type": "boolean"},
                "run_id": {"type": "string"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": True,
    },
    {
        "name": "gmail_export",
        "description": (
            "Save one Gmail message as the original HTML plus a PDF and a PNG, with a headers block "
            "(From, To, Date, Subject, Message-ID) and inline images. Read-only. "
            "Files land in the run artifacts folder. Label anything you reconstruct."
        ),
        "schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "run_id": {"type": "string"}},
            "required": ["id", "run_id"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": True,
    },
    {
        "name": "web_screenshot",
        "description": (
            "Open a public http or https URL in the bundled headless Chromium and save a full-page PNG. "
            "Tall pages are joined from sections. truncated is true, with height, when the page is longer than 20000px. "
            "warning is set for HTTP 400 or above, and when a short fallback image was saved instead. "
            "Set pdf to true to also save a PDF. file:// and private or internal addresses are refused. "
            "Use this instead of the native browser tools: this profile has no terminal toolset, "
            "so Hermes only offers browser_vault, not navigation or screenshots."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "run_id": {"type": "string"},
                "pdf": {"type": "boolean"},
            },
            "required": ["url", "run_id"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": True,
    },
    {
        "name": "artifact_bundle",
        "description": (
            "Zip this run and write index.md, index.csv, and index.pdf. "
            "Source, date, subject, and URL are filled from the sidecar saved beside each file. "
            "Pass groups as one folder per requested item. A group with no files is marked NOT FOUND. "
            "Include only files that answer that item."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "rows": {"type": "array"},
                "groups": {"type": "array"},
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
        "approval": "",
        "read_only": False,
    },
)


def install_bridge(home: Path) -> Path:
    """Copy the stdio bridge into the Hermes home. The file contains no tokens."""
    source = repo_root() / "scripts" / "herdz-gmail-mcp.py"
    text = source.read_text(encoding="utf-8") if source.is_file() else ""
    if "HERDZ_GMAIL_SOCK" not in text:
        raise ConnectionError("gmail bridge is missing")
    destination = Path(home) / "bin" / "herdz-gmail-mcp"
    destination.parent.mkdir(parents=True, exist_ok=True)
    _write_private(destination, text if text.endswith("\n") else text + "\n", mode=0o755)
    return destination


def sync_gmail_profiles(home: Path, agents: list[str]) -> None:
    """Write the Gmail MCP server into the selected profiles and remove it from the others.

    Captain profiles are never opened. ``general`` is the Hermes default profile,
    so its file is ``<home>/config.yaml``.
    """
    selected: list[str] = []
    for agent in agents:
        name = str(agent).strip()
        if is_captain(name):
            raise ConnectionError("captain profiles do not receive Gmail")
        if not _SLUG.fullmatch(name):
            raise ConnectionError("agent id is invalid")
        if name not in selected:
            selected.append(name)
    ids = set(selected)
    ids.add("general")
    folder = Path(home) / "profiles"
    if folder.is_dir():
        for path in folder.iterdir():
            if path.is_dir() and not path.name.startswith("."):
                ids.add(path.name)
    for agent in sorted(ids):
        if is_captain(agent):
            continue
        _apply_profile(Path(home), agent, agent in selected)
    install_bridge(home)


def set_gmail_block(text: str, profile: str, enabled: bool) -> str:
    """Insert or remove the managed Gmail server without rewriting the rest of the file."""
    if not _SLUG.fullmatch(profile):
        raise ConnectionError("agent id is invalid")
    original = text if text.endswith("\n") else text + "\n"
    if not enabled and "herdz-gmail" not in original and "herdz-gmail-mcp" not in original:
        return original
    cleaned = _collapse_empty_mcp(_drop_managed_gmail(original))
    if not enabled:
        return cleaned
    block = _server_block(profile)
    if re.search(r"(?m)^mcp_servers:\s*\{\}\s*$", cleaned):
        updated = re.sub(r"(?m)^mcp_servers:\s*\{\}\s*$", "mcp_servers:\n" + block, cleaned, count=1)
    elif re.search(r"(?m)^mcp_servers:\s*$", cleaned):
        updated = re.sub(r"(?m)^mcp_servers:\s*$", "mcp_servers:\n" + block, cleaned, count=1)
    else:
        updated = cleaned.rstrip() + "\n\nmcp_servers:\n" + block + "\n"
    return updated if updated.endswith("\n") else updated + "\n"


class GmailTools:
    """MCP tool calls. One instance serves every profile; the profile arrives per connection."""

    def __init__(self, home: Path, token_path: Path, catalog_path: Path, client_pair, opener) -> None:
        self.home = Path(home)
        self.token_path = Path(token_path)
        self.catalog_path = Path(catalog_path)
        self.client_pair = client_pair
        self.opener = opener

    def dispatch(self, message: dict, profile: str) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "invalid request")
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if not isinstance(method, str) or not isinstance(params, dict):
            return _rpc_error(request_id, -32600, "invalid request")
        if request_id is None and method.startswith("notifications/"):
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "herdz-gmail", "version": "1"},
                    "instructions": (
                        "Gmail for the HERDZ owner. gmail_send and gmail_trash do nothing "
                        "until the owner approves that action in the HERDZ panel. "
                        "Do not ask for a password or a token."
                    ),
                },
            }
        if method == "tools/list":
            tools = []
            for tool in TOOLS:
                tools.append(
                    {
                        "name": tool["name"],
                        "description": tool["description"],
                        "inputSchema": tool["schema"],
                        "annotations": {
                            "readOnlyHint": bool(tool.get("read_only")),
                            "destructiveHint": tool["approval"] == "delete",
                        },
                    }
                )
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}
        if method == "tools/call":
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return _rpc_error(request_id, -32602, "invalid params")
            result = self.call(profile, name, arguments)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        if method.startswith("notifications/"):
            return None
        return _rpc_error(request_id, -32601, "method not found")

    def call(self, profile: str, name: str, arguments: dict) -> dict:
        tool = next((item for item in TOOLS if item["name"] == name), None)
        if tool is None:
            return _tool({"error": "unknown gmail tool"}, error=True)
        if is_captain(profile) or not _SLUG.fullmatch(profile or ""):
            return _tool({"error": "captain profiles do not receive Gmail"}, error=True)
        if name == "artifact_bundle":
            return _bundle_artifacts(self.home, profile, arguments)
        if name == "web_screenshot":
            return _web_screenshot(self.home, profile, arguments)
        pair = self.client_pair() if self.client_pair else None
        client_id, client_secret = pair if pair else ("", "")
        store = TokenStore(self.token_path)
        try:
            access = ensure_fresh(store, client_id, client_secret, self.opener)
        except GmailReconnect:
            return _tool({"error": "Gmail needs to be connected again in HERDZ"}, error=True)
        except ConnectionError as exc:
            return _tool({"error": _public_error(str(exc))}, error=True)
        catalog = self._catalog()
        conn = catalog.connections.get("gmail")
        if conn is None or not conn.enabled or profile not in conn.agents:
            return _tool({"error": "This profile does not have Gmail in HERDZ"}, error=True)
        if tool["approval"] and _gmail_action_needs_confirm(self.home, profile):
            action = _approval_action(tool["approval"], arguments)
            blocked = _require_approval(catalog, profile, action)
            if blocked:
                return _tool(blocked, error=True)
        if name == "gmail_count" and _scope_allows_read(str(account_record(store).get("scope") or "")) is False:
            return _tool({"error": _SCOPE_MESSAGE}, error=True)
        try:
            payload = _gmail_call(self.opener, access, name, arguments, home=self.home, profile=profile)
        except ConnectionError as exc:
            if str(exc) != "gmail access was revoked":
                return _tool({"error": _scrub(str(exc), access, client_secret)}, error=True)
            try:
                access = ensure_fresh(store, client_id, client_secret, self.opener, always=True)
                payload = _gmail_call(self.opener, access, name, arguments, home=self.home, profile=profile)
            except GmailReconnect:
                return _tool({"error": "Gmail needs to be connected again in HERDZ"}, error=True)
            except ConnectionError:
                record = account_record(store)
                record["needs_reconnect"] = True
                record.pop("access_token", None)
                store.put(ACCOUNT_KEY, record)
                return _tool({"error": "Gmail needs to be connected again in HERDZ"}, error=True)
        return _tool(_scrub_obj(payload, access, client_secret))

    def _catalog(self) -> Catalog:
        catalog = Catalog(self.catalog_path)
        token_path = self.token_path

        def ready(ident: str) -> bool:
            return ident == "gmail" and account_is_connected(token_path)

        catalog.account_ready = ready
        return catalog


def start_gmail_mcp(home: Path, token_path: Path, catalog_path: Path, client_pair, opener) -> None:
    """Listen on the Hermes-home socket. Failures are silent and contain no tokens."""
    try:
        install_bridge(home)
    except (ConnectionError, OSError):
        pass
    tools = GmailTools(home, token_path, catalog_path, client_pair, opener)
    folder = Path(home) / "swarm-bot"
    folder.mkdir(parents=True, exist_ok=True)
    sock_path = folder / SOCKET_NAME
    try:
        if sock_path.exists() or sock_path.is_socket():
            sock_path.unlink()
    except OSError:
        return
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        _give_owner(sock_path)
        listener.listen(8)
    except OSError:
        listener.close()
        return

    def loop() -> None:
        while True:
            try:
                conn, _addr = listener.accept()
            except OSError:
                return
            threading.Thread(target=_serve_connection, args=(conn, tools), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()


def _serve_connection(conn: socket.socket, tools: GmailTools) -> None:
    conn.settimeout(180)
    stream = conn.makefile("rwb")
    try:
        line = stream.readline(512)
        if not line:
            return
        try:
            hello = json.loads(line.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return
        profile = str(hello.get("profile") or "") if isinstance(hello, dict) else ""
        if not _SLUG.fullmatch(profile):
            return
        framing = ""
        while True:
            message, framing = _read_frame(stream, framing)
            if message is None:
                break
            response = tools.dispatch(message, profile)
            if response is not None:
                _write_frame(stream, response, content_length=framing == "length")
                stream.flush()
    except (OSError, json.JSONDecodeError, ConnectionError, ValueError):
        return
    finally:
        try:
            conn.close()
        except OSError:
            return


def _apply_profile(home: Path, agent: str, enabled: bool) -> None:
    try:
        path = config_path(home, agent)
    except HermesSkillError:
        return
    if not path.is_file():
        if enabled:
            raise ConnectionError(f"{agent} config was not found")
        return
    text = path.read_text(encoding="utf-8")
    updated = set_gmail_block(text, "general" if agent in {"", "default"} else agent, enabled)
    if updated != (text if text.endswith("\n") else text + "\n"):
        from hermes_swarm.config_guard import safe_write_config
        safe_write_config(home, agent, path, updated, mode=path.stat().st_mode & 0o777)
        _give_owner(path)
    profile_name = "general" if agent in {"", "default"} else agent
    mcp_path = path.parent / "mcp.json"
    if mcp_path.is_file() or enabled:
        _write_mcp_json(mcp_path, profile_name, enabled)
    if agent in {"", "general", "default"}:
        panel = home / "profiles" / "general"
        if panel.is_dir():
            _write_mcp_json(panel / "mcp.json", "general", enabled)


def _write_mcp_json(path: Path, profile: str, enabled: bool) -> None:
    raw: dict = {}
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
    if enabled:
        servers["gmail"] = {
            "command": "python3",
            "args": [BRIDGE_CONTAINER, "--profile", profile],
        }
    else:
        servers.pop("gmail", None)
    raw["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(path, json.dumps(raw, indent=2) + "\n", mode=0o600)


def _server_block(profile: str) -> str:
    return "\n".join(
        [
            BEGIN,
            "  gmail:",
            "    command: python3",
            "    args:",
            f"      - {BRIDGE_CONTAINER}",
            "      - --profile",
            f"      - {profile}",
            "    enabled: true",
            "    timeout: 180",
            "    connect_timeout: 60",
            END,
        ]
    )


def _drop_managed_gmail(text: str) -> str:
    stripped = re.sub(r"(?ms)^# herdz-gmail: begin\n.*?\n# herdz-gmail: end\n?", "", text)
    lines = stripped.splitlines()
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.strip() == "gmail:" and line.startswith("  ") and not line.startswith("   "):
            block = [line]
            index += 1
            while index < len(lines):
                nxt = lines[index]
                if nxt.strip() == "":
                    block.append(nxt)
                    index += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip(" "))
                if indent >= 4:
                    block.append(nxt)
                    index += 1
                    continue
                break
            if "herdz-gmail-mcp" in "\n".join(block):
                continue
            kept.extend(block)
            continue
        kept.append(line)
        index += 1
    return "\n".join(kept).rstrip() + "\n"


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
    return "\n".join(kept).rstrip() + "\n"


def _require_approval(catalog: Catalog, profile: str, action: str) -> dict | None:
    if not needs_approval(action):
        return {"error": "approval required"}
    try:
        catalog.authorize(profile, "gmail", action)
    except ConnectionError as exc:
        text = str(exc)
        if text != "approval required":
            return {"error": _public_error(text)}
        pending = [
            item
            for item in catalog.approvals.values()
            if item.state == "pending" and item.connection_id == "gmail" and item.agent_id == profile and item.action == action
        ]
        if not pending:
            catalog.request_approval("gmail", profile, action)
        return {"error": "approval required", "action": action}
    return None


def _gmail_action_needs_confirm(home: Path, profile: str) -> bool:
    from hermes_swarm.access_mode import confirm_gmail_action

    return confirm_gmail_action(home, profile)


def _approval_action(kind: str, arguments: dict) -> str:
    if kind == "send":
        subject = " ".join(str(arguments.get("subject") or "").split())[:40]
        return f"send email {subject}".strip()[:80]
    ident = str(arguments.get("id") or "").strip()[:40]
    return f"delete email {ident}".strip()[:80]


def _bundle_artifacts(home: Path, profile: str, arguments: dict) -> dict:
    from hermes_swarm.artifacts import ArtifactError, bundle_run

    run_id = str(arguments.get("run_id") or "").strip()
    rows = arguments.get("rows") if isinstance(arguments.get("rows"), list) else []
    if "groups" in arguments and not isinstance(arguments.get("groups"), list):
        return _tool({"error": "artifact path is not allowed"}, error=True)
    groups = arguments.get("groups") if isinstance(arguments.get("groups"), list) else None
    try:
        saved = bundle_run(home, profile, run_id, rows, groups)
    except ArtifactError as exc:
        return _tool({"error": str(exc)}, error=True)
    return _tool(saved)


def _gmail_search(opener, access: str, arguments: dict) -> dict:
    query = " ".join(str(arguments.get("query") or "").split())[:500]
    raw_limit = arguments.get("limit")
    if raw_limit in (None, ""):
        limit = 1000
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = 1000
    limit = max(1, min(limit, 5000))
    rows: list[dict[str, str]] = []
    page = ""
    estimate = 0
    truncated = False
    seen_pages: set[str] = set()
    while len(rows) < limit:
        params = {"q": query, "maxResults": str(min(100, limit - len(rows)))}
        if page:
            if page in seen_pages:
                truncated = True
                break
            seen_pages.add(page)
            params["pageToken"] = page
        payload = _request(opener, access, "GET", _API + "/messages?" + urlencode(params))
        try:
            estimate = int((payload.get("resultSizeEstimate") if isinstance(payload, dict) else 0) or estimate or 0)
        except (TypeError, ValueError):
            estimate = estimate or 0
        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(messages, list) or not messages:
            break
        for item in messages:
            if isinstance(item, dict) and item.get("id"):
                rows.append({"id": str(item.get("id") or ""), "threadId": str(item.get("threadId") or "")})
            if len(rows) >= limit:
                break
        page = str(payload.get("nextPageToken") or "") if isinstance(payload, dict) else ""
        if len(rows) >= limit and page:
            truncated = True
            break
        if not page:
            break
    detailed = []
    for row in rows:
        headers = _metadata_headers(opener, access, row["id"])
        detailed.append({**row, "from": headers.get("from", ""), "subject": headers.get("subject", ""), "date": headers.get("date", "")})
    return {
        "query": query,
        "messages": detailed,
        "truncated": truncated,
        "resultSizeEstimate": max(0, estimate),
        "resultSizeEstimateMeaning": "estimate, may be capped",
    }


def _metadata_headers(opener, access: str, ident: str) -> dict[str, str]:
    query = urlencode({"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]}, doseq=True)
    try:
        payload = _request(opener, access, "GET", f"{_API}/messages/{ident}?{query}")
    except ConnectionError:
        return {}
    body = payload.get("payload") if isinstance(payload, dict) else {}
    return {"from": _header(body, "from"), "subject": _header(body, "subject"), "date": _header(body, "date")}


def _gmail_read(opener, access: str, arguments: dict) -> dict:
    ident = _message_id(arguments.get("id"))
    payload = _request(opener, access, "GET", f"{_API}/messages/{ident}?format=full")
    body = payload.get("payload") if isinstance(payload, dict) else {}
    text = _plain(body)
    full = bool(arguments.get("full"))
    try:
        offset = max(0, int(arguments.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(arguments.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        limit = 400000 if full else 6000
    limit = max(1, min(limit, 400000))
    return {
        "id": ident,
        "from": _header(body, "from"),
        "to": _header(body, "to"),
        "subject": _header(body, "subject"),
        "date": _header(body, "date"),
        "message_id": _header(body, "message-id"),
        "snippet": str(payload.get("snippet") or "")[:500] if isinstance(payload, dict) else "",
        "text": text[offset : offset + limit],
        "offset": offset,
        "length": len(text),
        "truncated": offset + limit < len(text),
    }


def _gmail_attachments(opener, access: str, arguments: dict, *, home: Path | None, profile: str) -> dict:
    ident = _message_id(arguments.get("id"))
    payload = _request(opener, access, "GET", f"{_API}/messages/{ident}?format=full")
    body = payload.get("payload") if isinstance(payload, dict) else {}
    found = _attachment_parts(body)
    download = bool(arguments.get("download"))
    saved = []
    if download:
        if home is None:
            raise ConnectionError("artifacts folder is not available")
        run_id = str(arguments.get("run_id") or "gmail").strip() or "gmail"
        from hermes_swarm.artifacts import ArtifactError, write_bytes, write_meta

        meta = {
            "message_id": ident,
            "thread_id": str(payload.get("threadId") or "") if isinstance(payload, dict) else "",
            "from": _header(body, "from"),
            "to": _header(body, "to"),
            "date": _header(body, "date"),
            "subject": _header(body, "subject"),
            "source_url": "",
        }
        for part in found:
            data = _attachment_bytes(opener, access, ident, part["attachmentId"])
            try:
                saved.append(write_bytes(home, profile, run_id, part["filename"], data))
                write_meta(home, profile, run_id, part["filename"], {**meta, "attachment_filename": part["filename"]})
            except ArtifactError as exc:
                raise ConnectionError(str(exc)) from None
    public = [{key: part[key] for key in ("filename", "mimeType", "size") if key in part} for part in found]
    return {"id": ident, "attachments": public, "files": saved}


def _gmail_export(opener, access: str, arguments: dict, *, home: Path | None, profile: str) -> dict:
    if home is None:
        raise ConnectionError("artifacts folder is not available")
    ident = _message_id(arguments.get("id"))
    run_id = str(arguments.get("run_id") or "").strip()
    payload = _request(opener, access, "GET", f"{_API}/messages/{ident}?format=full")
    body = payload.get("payload") if isinstance(payload, dict) else {}
    headers = {
        "From": _header(body, "from"),
        "To": _header(body, "to"),
        "Date": _header(body, "date"),
        "Subject": _header(body, "subject"),
        "Message-ID": _header(body, "message-id"),
    }
    html_body = _html_part(body) or "<pre>" + _escape(_plain(body)) + "</pre>"
    from hermes_swarm.artifacts import ArtifactError, run_dir, write_bytes, write_meta

    try:
        folder = run_dir(home, profile, run_id)
    except ArtifactError as exc:
        raise ConnectionError(str(exc)) from None
    for part in _attachment_parts(body):
        if not str(part.get("mimeType") or "").startswith("image/"):
            continue
        data = _attachment_bytes(opener, access, ident, part["attachmentId"])
        cid = part.get("contentId") or part["filename"]
        html_body = html_body.replace("cid:" + cid, "data:" + part["mimeType"] + ";base64," + base64.b64encode(data).decode())
    document = _evidence_html(headers, html_body)
    html_name = f"{ident}.html"
    html_path = folder / html_name
    html_path.write_text(document, encoding="utf-8")
    from hermes_swarm.artifacts import own_path

    own_path(html_path, directory=False)
    pdf_name = f"{ident}.pdf"
    png_name = f"{ident}.png"
    _render_chromium(html_path, folder / pdf_name, folder / png_name, home=home)
    files = []
    meta = {
        "message_id": ident,
        "thread_id": str(payload.get("threadId") or "") if isinstance(payload, dict) else "",
        "from": headers["From"],
        "to": headers["To"],
        "date": headers["Date"],
        "subject": headers["Subject"],
        "attachment_filename": "",
        "source_url": "",
    }
    for name in (html_name, pdf_name, png_name):
        path = folder / name
        if path.is_file():
            files.append(write_bytes(home, profile, run_id, name, path.read_bytes()))
            write_meta(home, profile, run_id, name, meta)
    return {"id": ident, "files": files, "note": "Original message export. Label anything you reconstruct."}


def _gmail_call(opener, access: str, name: str, arguments: dict, *, home: Path | None = None, profile: str = "") -> dict:
    if name == "gmail_search":
        return _gmail_search(opener, access, arguments)
    if name == "gmail_count":
        return _inbox_count(opener, access)
    if name == "gmail_read":
        return _gmail_read(opener, access, arguments)
    if name == "gmail_attachments":
        return _gmail_attachments(opener, access, arguments, home=home, profile=profile)
    if name == "gmail_export":
        return _gmail_export(opener, access, arguments, home=home, profile=profile)
    if name in {"gmail_draft", "gmail_send"}:
        raw = _rfc822(arguments)
        if name == "gmail_draft":
            return _request(opener, access, "POST", _API + "/drafts", {"message": {"raw": raw}})
        return _request(opener, access, "POST", _API + "/messages/send", {"raw": raw})
    if name == "gmail_trash":
        ident = _message_id(arguments.get("id"))
        payload = _request(opener, access, "POST", f"{_API}/messages/{ident}/trash", {})
        return {"id": str(payload.get("id") or ident) if isinstance(payload, dict) else ident, "trashed": True}
    raise ConnectionError("unknown gmail tool")


def _request(opener, access: str, method: str, url: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": "Bearer " + access, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with opener(request, timeout=20) as response:
            raw = response.read(1_000_000)
            status = int(getattr(response, "status", 200) or 200)
    except Exception as exc:
        status = int(getattr(exc, "code", 0) or 0)
        reader = getattr(exc, "read", None)
        raw = b""
        if callable(reader):
            try:
                chunk = reader()
                raw = chunk if isinstance(chunk, bytes) else b""
            except Exception:
                raw = b""
        if status == 0:
            raise ConnectionError("gmail request failed") from None
    if isinstance(raw, str):
        raw = raw.encode()
    if len(raw) > 8_000_000:
        raise ConnectionError("Gmail response is too large to read")
    text = raw.decode("utf-8", "replace")
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError:
        raise ConnectionError("Gmail returned a response the panel could not read") from None
    if not isinstance(payload, dict):
        raise ConnectionError("Gmail returned a response the panel could not read")
    if status == 401 or payload.get("error") == "invalid_grant":
        raise ConnectionError("gmail access was revoked")
    if _missing_read_scope(status, payload):
        raise ConnectionError(_SCOPE_MESSAGE)
    if status >= 400 or payload.get("error"):
        raise ConnectionError("gmail request failed")
    return payload


def _missing_read_scope(status: int, payload: dict) -> bool:
    if status != 403:
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    if "insufficient" in str(error.get("message") or "").lower():
        return True
    for item in error.get("errors") or []:
        if isinstance(item, dict) and "insufficient" in str(item.get("reason") or "").lower():
            return True
    return False


def _scope_allows_read(scope: str) -> bool | None:
    text = scope or ""
    if not text.strip():
        return None
    return any(marker in text for marker in _READ_SCOPE_MARKERS)


def _inbox_count(opener, access: str) -> dict:
    payload = _request(opener, access, "GET", _API + "/labels/INBOX")
    def number(name: str) -> int:
        try:
            return max(0, int(payload.get(name) or 0))
        except (TypeError, ValueError):
            return 0
    return {
        "label": "INBOX",
        "messagesTotal": number("messagesTotal"),
        "messagesUnread": number("messagesUnread"),
    }


def _message_id(value) -> str:
    ident = str(value or "").strip()
    if not _GMAIL_ID.fullmatch(ident):
        raise ConnectionError("gmail message id is invalid")
    return ident


def _rfc822(arguments: dict) -> str:
    to = str(arguments.get("to") or "").strip()
    subject = " ".join(str(arguments.get("subject") or "").split())
    body = str(arguments.get("body") or "")
    if not _EMAIL.fullmatch(to) or len(to) > 200:
        raise ConnectionError("gmail recipient is invalid")
    if not subject or len(subject) > 200 or any(char in subject for char in "\r\n"):
        raise ConnectionError("gmail subject is invalid")
    if len(body) > 100_000:
        raise ConnectionError("gmail message is too large")
    lines = [
        f"To: {to}",
        f"Subject: {subject}",
        "Content-Type: text/plain; charset=utf-8",
        "MIME-Version: 1.0",
        "",
        body,
    ]
    raw = "\r\n".join(lines).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _header(payload, name: str) -> str:
    if not isinstance(payload, dict):
        return ""
    for item in payload.get("headers") or []:
        if isinstance(item, dict) and str(item.get("name") or "").lower() == name:
            return str(item.get("value") or "")[:500]
    return ""


def _plain(payload) -> str:
    """Prefer text/plain. An HTML-only message is converted to plain text."""
    plain = _mime_text(payload, "text/plain")
    if plain.strip():
        return plain
    return _html_to_text(_mime_text(payload, "text/html"))


def _mime_text(payload, mime: str) -> str:
    if not isinstance(payload, dict):
        return ""
    body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
    data = str(body.get("data") or "")
    if str(payload.get("mimeType") or "").lower() == mime and data:
        return _b64(data)
    for part in payload.get("parts") or []:
        found = _mime_text(part, mime)
        if found.strip():
            return found
    return ""


def _attachment_parts(payload, found=None) -> list[dict]:
    rows = found if found is not None else []
    if not isinstance(payload, dict):
        return rows
    body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
    attachment_id = str(body.get("attachmentId") or "")
    filename = str(payload.get("filename") or "")
    if attachment_id and filename:
        headers = {str(item.get("name") or "").lower(): str(item.get("value") or "") for item in payload.get("headers") or [] if isinstance(item, dict)}
        rows.append(
            {
                "filename": _safe_filename(filename),
                "mimeType": str(payload.get("mimeType") or "application/octet-stream"),
                "size": int(body.get("size") or 0),
                "attachmentId": attachment_id,
                "contentId": headers.get("content-id", "").strip("<>"),
            }
        )
    for part in payload.get("parts") or []:
        _attachment_parts(part, rows)
    return rows


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "attachment"
    return cleaned[:120]


def _attachment_bytes(opener, access: str, message_id: str, attachment_id: str) -> bytes:
    payload = _request(opener, access, "GET", f"{_API}/messages/{message_id}/attachments/{attachment_id}")
    data = str(payload.get("data") or "")
    return base64.urlsafe_b64decode(data + ("=" * (-len(data) % 4)))


def _html_part(payload) -> str:
    raw = _mime_text(payload, "text/html")
    if not raw:
        return ""
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "", raw)
    return re.sub(r"(?is)<style\b[^>]*>.*?</style>", "", text)


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _evidence_html(headers: dict[str, str], body: str) -> str:
    lines = "\n".join(f"{key}: {value}" for key, value in headers.items())
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<style>body{font-family:sans-serif;margin:24px;color:#111}"
        ".headers{white-space:pre-wrap;border-bottom:1px solid #ccc;padding-bottom:12px;margin-bottom:16px}</style>"
        f"</head><body><pre class=\"headers\">{_escape(lines)}</pre>{body}</body></html>"
    )


def _render_chromium(html_path: Path, pdf_path: Path, png_path: Path, *, home: Path) -> None:
    from hermes_swarm.chromium_render import RenderError, render_documents

    try:
        render_documents(html_path, pdf_path, png_path, home=home)
    except RenderError as exc:
        raise ConnectionError(str(exc)) from None


def _web_screenshot(home: Path, profile: str, arguments: dict) -> dict:
    from hermes_swarm.artifacts import ArtifactError, own_path, run_dir, write_bytes, write_meta
    from hermes_swarm.chromium_render import RenderError, render_url
    from hermes_swarm.chromium_render import public_http_url

    url = str(arguments.get("url") or "").strip()
    run_id = str(arguments.get("run_id") or "").strip()
    want_pdf = bool(arguments.get("pdf"))
    try:
        safe = public_http_url(url)
        folder = run_dir(home, profile, run_id)
    except (ArtifactError, RenderError) as exc:
        return _tool({"error": str(exc)}, error=True)
    stem = _shot_stem(safe)
    png = folder / f"{stem}.png"
    pdf = folder / f"{stem}.pdf" if want_pdf else None
    try:
        info = render_url(safe, png, pdf, home=home)
    except RenderError as exc:
        return _tool({"error": str(exc)}, error=True)
    files = []
    names = [png.name, *[str(name) for name in info.get("parts") or []]]
    if pdf is not None:
        names.append(pdf.name)
    meta = {
        "message_id": "",
        "thread_id": "",
        "from": "",
        "to": "",
        "date": "",
        "subject": "",
        "attachment_filename": "",
        "source_url": safe,
    }
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        path = folder / name
        if path.is_file():
            own_path(path, directory=False)
            files.append(write_bytes(home, profile, run_id, path.name, path.read_bytes()))
            write_meta(home, profile, run_id, path.name, meta)
    if not files:
        return _tool({"error": "Chromium did not write a screenshot"}, error=True)
    body: dict = {"url": safe, "files": files}
    if info.get("fallback"):
        body["fallback"] = True
    if info.get("truncated"):
        body["truncated"] = True
        body["height"] = info.get("height")
    if info.get("warning"):
        body["warning"] = info["warning"]
    if info.get("status"):
        body["status"] = info["status"]
    return _tool(body)


def _shot_stem(url: str) -> str:
    import hashlib
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "page").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:40] or "page"
    digest = hashlib.sha256(url.encode()).hexdigest()[:8]
    return f"{slug}-{digest}"


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    import html as html_lib

    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", " ", html)
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _b64(data: str) -> str:
    try:
        pad = "=" * (-len(data) % 4)
        return base64.urlsafe_b64decode(data + pad).decode("utf-8", "replace")
    except (ValueError, UnicodeError):
        return ""


def _read_frame(stream, framing: str = "") -> tuple[dict | None, str]:
    """Read one MCP message. Hermes stdio is newline JSON. Content-Length still works."""
    while True:
        line = stream.readline(1_000_000)
        if not line:
            return None, framing
        stripped = line.strip()
        if stripped:
            break
    if stripped.startswith(b"{") or stripped.startswith(b"["):
        try:
            payload = json.loads(stripped.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return None, framing or "newline"
        return (payload if isinstance(payload, dict) else None), "newline"
    headers: dict[str, str] = {}
    while True:
        if not line:
            return None, "length"
        if line in (b"\r\n", b"\n"):
            break
        if b":" in line:
            key, value = line.split(b":", 1)
            headers[key.decode("ascii", "replace").lower().strip()] = value.decode("ascii", "replace").strip()
        line = stream.readline(8192)
    try:
        length = int(headers.get("content-length") or "0")
    except ValueError:
        return None, "length"
    if length <= 0 or length > 1_000_000:
        return None, "length"
    raw = stream.read(length)
    if len(raw) != length:
        return None, "length"
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None, "length"
    return (payload if isinstance(payload, dict) else None), "length"


def _write_frame(stream, payload: dict, *, content_length: bool = False) -> None:
    body = json.dumps(payload).encode()
    if content_length:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        return
    stream.write(body + b"\n")


def publish_gmail_status(home: Path, store, client_id: str, client_secret: str, opener) -> dict:
    """Write the public Gmail state the gateway plugin reads. Tokens stay in the store."""
    from hermes_swarm.gmail_connect import GATEWAY_NOTE, public_status, write_gmail_public

    if store is None:
        status = {"state": "disconnected", "email": "", "gateway": GATEWAY_NOTE, "tools": ""}
    else:
        try:
            status = public_status(
                store,
                client_id,
                client_secret,
                opener,
                refresh=bool(client_id and client_secret),
            )
        except Exception:
            status = {"state": "disconnected", "email": "", "gateway": GATEWAY_NOTE}
        loaded = probe_gmail_bridge(Path(home) / "swarm-bot" / SOCKET_NAME)
        status["tools"] = "ok" if status.get("state") == "connected" and loaded else ("not_loading" if status.get("state") == "connected" else "")
    try:
        write_gmail_public(Path(home), status)
    except OSError:
        return status
    return status


def probe_gmail_bridge(sock_path: Path, timeout: float = 2) -> bool:
    """True when initialize and tools/list both answer on the newline MCP socket."""
    if not sock_path.is_file() and not sock_path.exists():
        return False
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(sock_path))
        client.sendall(b'{"profile":"general"}\n')
        client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
        first = _read_socket_line(client)
        if b"herdz-gmail" not in first:
            return False
        client.sendall(b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
        second = _read_socket_line(client)
        return b"gmail_search" in second
    except OSError:
        return False
    finally:
        try:
            client.close()
        except OSError:
            pass


def _read_socket_line(client: socket.socket) -> bytes:
    data = b""
    while b"\n" not in data:
        chunk = client.recv(65536)
        if not chunk:
            break
        data += chunk
        if len(data) > 1_000_000:
            break
    return data


def _rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool(payload: dict, *, error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": error,
    }


def _public_error(text: str) -> str:
    cleaned = " ".join((text or "").split())
    if not cleaned or "token" in cleaned.lower() or "secret" in cleaned.lower():
        return "gmail request failed"
    return cleaned[:160]


def _scrub(text: str, *secrets: str) -> str:
    cleaned = text or ""
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in cleaned:
            cleaned = cleaned.replace(secret, "")
    return cleaned


def _scrub_obj(payload: dict, *secrets: str) -> dict:
    text = _scrub(json.dumps(payload), *secrets)
    try:
        loaded = json.loads(text or "{}")
    except json.JSONDecodeError:
        return {"error": "gmail request failed"}
    return loaded if isinstance(loaded, dict) else {"error": "gmail request failed"}


def _write_private(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    uid = gid = None
    if path.is_file():
        stat = path.stat()
        uid, gid = stat.st_uid, stat.st_gid
        if not mode:
            mode = stat.st_mode & 0o777
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    os.chmod(temporary, mode or 0o600)
    if uid is not None:
        try:
            os.chown(temporary, uid, gid)
        except OSError:
            pass
    os.replace(temporary, path)
    _give_owner(path)


def _give_owner(path: Path) -> None:
    owner = os.environ.get("HERMES_SWARM_BOT_OWNER", "")
    if ":" not in owner:
        return
    uid, gid = owner.split(":", 1)
    try:
        os.chown(path, int(uid), int(gid))
    except (OSError, ValueError):
        return
