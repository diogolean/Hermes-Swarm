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
            "resultSizeEstimate is an estimate and may be capped (201 often means there are more). "
            "It is not an exact count. Use gmail_count for INBOX totals."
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
        "description": "Read one Gmail message: from, subject, date, and text body. Read-only.",
        "schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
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
            payload = _gmail_call(self.opener, access, name, arguments)
        except ConnectionError as exc:
            if str(exc) != "gmail access was revoked":
                return _tool({"error": _scrub(str(exc), access, client_secret)}, error=True)
            try:
                access = ensure_fresh(store, client_id, client_secret, self.opener, always=True)
                payload = _gmail_call(self.opener, access, name, arguments)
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
        _write_private(path, updated, mode=path.stat().st_mode & 0o777)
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
            if nxt >= len(lines) or (lines[nxt] and not lines[nxt].startswith(" ")):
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


def _gmail_call(opener, access: str, name: str, arguments: dict) -> dict:
    if name == "gmail_search":
        query = " ".join(str(arguments.get("query") or "").split())[:500]
        try:
            limit = int(arguments.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 20))
        url = _API + "/messages?" + urlencode({"q": query, "maxResults": str(limit)})
        payload = _request(opener, access, "GET", url)
        messages = payload.get("messages") if isinstance(payload, dict) else None
        rows = []
        if isinstance(messages, list):
            for item in messages[:limit]:
                if isinstance(item, dict):
                    rows.append({"id": str(item.get("id") or ""), "threadId": str(item.get("threadId") or "")})
        estimate = payload.get("resultSizeEstimate") if isinstance(payload, dict) else 0
        try:
            estimate = int(estimate or 0)
        except (TypeError, ValueError):
            estimate = 0
        estimate = max(0, estimate)
        return {
            "query": query,
            "messages": rows,
            "resultSizeEstimate": estimate,
            "resultSizeEstimateMeaning": "estimate, may be capped",
        }
    if name == "gmail_count":
        return _inbox_count(opener, access)
    if name == "gmail_read":
        ident = _message_id(arguments.get("id"))
        payload = _request(opener, access, "GET", f"{_API}/messages/{ident}?format=full")
        body = payload.get("payload") if isinstance(payload, dict) else {}
        return {
            "id": ident,
            "from": _header(body, "from"),
            "subject": _header(body, "subject"),
            "date": _header(body, "date"),
            "snippet": str(payload.get("snippet") or "")[:500] if isinstance(payload, dict) else "",
            "text": _plain(body)[:6000],
        }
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
