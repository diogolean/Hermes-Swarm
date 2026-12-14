"""Gmail uses the panel Web client. Tokens stay encrypted. Send waits for approval."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog, ConnectionError
from hermes_swarm.gmail_connect import (
    ACCOUNT_KEY,
    ensure_fresh,
    finish_gmail,
    public_status,
)
from hermes_swarm.gmail_mcp import GmailTools, set_gmail_block, start_gmail_mcp, sync_gmail_profiles
from hermes_swarm.oauth_dcr import TokenStore
from hermes_swarm.public_origin import PUBLIC_ORIGIN

CLIENT_ID = "herdz-web.apps.googleusercontent.com"
CLIENT_SECRET = "web-secret"
REFRESH = "refresh-ok"
ACCESS = "access-ok"
CODE = "auth-code"
EMAIL = "diogolean@gmail.com"
PUBLIC_HEADERS = {"Host": "herdz.diogolean.com", "X-Forwarded-Proto": "https"}


class _Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self._body = body

    def read(self, limit: int = -1) -> bytes:
        if limit is None or limit < 0:
            return self._body
        return self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def _values(name: str) -> str:
    if name == "HERDZ_GOOGLE_CLIENT_ID":
        return CLIENT_ID
    if name == "HERDZ_GOOGLE_CLIENT_SECRET":
        return CLIENT_SECRET
    return ""


def _http(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    payload = response.read()
    found = {key.lower(): value for key, value in response.getheaders()}
    conn.close()
    return response.status, payload, found


def _login(port: int) -> str:
    status, _body, headers = _http(
        port,
        "POST",
        "/api/login",
        json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        {"Content-Type": "application/json"},
    )
    assert status == 200
    return headers["set-cookie"].split(";", 1)[0]


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "memory:\n  memory_enabled: true\n\nmcp_servers: {}\n\napprovals:\n  mode: manual\n",
        encoding="utf-8",
    )
    captain = home / "profiles" / "captain-first-mate"
    captain.mkdir(parents=True)
    (captain / "config.yaml").write_text("marker: captain-untouched\n", encoding="utf-8")
    developer = home / "profiles" / "developer"
    developer.mkdir()
    (developer / "config.yaml").write_text("marker: developer\nmcp_servers: {}\n", encoding="utf-8")
    (home / "google_token.json").write_text('{"token":"plaintext"}\n', encoding="utf-8")
    return home


def test_web_connect_stores_encrypted_tokens_and_wires_general(tmp_path: Path):
    seen: dict[str, str] = {}

    def opener(request, timeout=20):
        del timeout
        url = request.full_url
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(request.data.decode())
            assert form["client_secret"][0] == CLIENT_SECRET
            assert form["redirect_uri"][0] == PUBLIC_ORIGIN + "/oauth/google/callback"
            assert form["code"][0] == CODE
            verifier = form["code_verifier"][0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            assert challenge == seen["challenge"]
            assert CLIENT_SECRET not in url
            body = {
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 3600,
                "scope": "openid email https://www.googleapis.com/auth/gmail.readonly",
            }
            return _Response(json.dumps(body).encode())
        if url.startswith("https://www.googleapis.com/oauth2/v3/userinfo"):
            assert request.get_header("Authorization") == "Bearer " + ACCESS
            return _Response(json.dumps({"email": EMAIL, "email_verified": True}).encode())
        if url.startswith("https://oauth2.googleapis.com/revoke"):
            form = parse_qs(request.data.decode())
            assert form["token"][0] == REFRESH
            return _Response(b"")
        raise AssertionError(url)

    home = _home(tmp_path)
    captain_before = (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes()
    developer_before = (home / "profiles" / "developer" / "config.yaml").read_bytes()
    catalog = Catalog(tmp_path / "connections.json")
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        catalog,
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
        secret_values=_values,
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        status, body, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/connect",
            b"{}",
            {"Content-Type": "application/json"},
        )
        assert status == 400
        assert b"authorize_url" not in body
        assert CLIENT_SECRET.encode() not in body
        status, _body, headers = _http(port, "GET", "/oauth/google/gmail/start")
        assert status == 302
        assert headers["location"].endswith("/?login=required")
        cookie = _login(port)
        status, _body, headers = _http(
            port,
            "GET",
            "/oauth/google/gmail/start",
            headers={"Cookie": cookie, **PUBLIC_HEADERS},
        )
        assert status == 302
        assert headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert "hg_" in headers["location"]
        assert CLIENT_SECRET not in headers["location"]
        status, body, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/connect",
            b"{}",
            {"Content-Type": "application/json", "Cookie": cookie, **PUBLIC_HEADERS},
        )
        assert status == 200
        started = json.loads(body.decode())
        authorize = started["authorize_url"]
        query = parse_qs(urlparse(authorize).query)
        seen["challenge"] = query["code_challenge"][0]
        assert query["state"][0].startswith("hg_")
        assert query["redirect_uri"][0] == PUBLIC_ORIGIN + "/oauth/google/callback"
        assert query["access_type"][0] == "offline"
        assert query["prompt"][0] == "consent"
        assert "gmail.readonly" in query["scope"][0]
        assert "gmail.compose" in query["scope"][0]
        assert "gmail.modify" in query["scope"][0]
        assert "openid" in query["scope"][0]
        assert CLIENT_SECRET not in authorize
        assert "127.0.0.1:53682" not in authorize
        status, _body, headers = _http(
            port,
            "GET",
            "/oauth/google/callback?code=" + CODE + "&state=" + query["state"][0],
            headers=PUBLIC_HEADERS,
        )
        assert status == 302
        assert headers["location"] == "/?conexoes=gmail"
        assert CODE not in headers["location"]
        assert REFRESH not in headers["location"]
        assert not (home / "google_token.json").exists()
        stored = TokenStore(tmp_path / "tokens.bin").get(ACCOUNT_KEY) or {}
        assert stored.get("refresh_token") == REFRESH
        assert stored.get("email") == EMAIL
        assert CLIENT_SECRET not in json.dumps(stored)
        blob = (tmp_path / "tokens.bin").read_bytes()
        assert REFRESH.encode() not in blob
        assert ACCESS.encode() not in blob
        assert CLIENT_SECRET.encode() not in blob
        config = (home / "config.yaml").read_text(encoding="utf-8")
        assert "memory_enabled: true" in config
        assert "mode: manual" in config
        assert "/opt/data/bin/herdz-gmail-mcp" in config
        assert "--profile" in config
        assert REFRESH not in config
        assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before
        assert (home / "profiles" / "developer" / "config.yaml").read_bytes() == developer_before
        assert catalog.connections["gmail"].agents == ["general"]
        assert catalog.connections["gmail"].enabled is True
        status, body, _headers = _http(port, "GET", "/api/connections", headers={"Cookie": cookie})
        listed = json.loads(body.decode())
        assert listed["gmail"]["state"] == "connected"
        assert listed["gmail"]["email"] == EMAIL
        assert "Restart the Hermes gateway" in listed["gmail"]["gateway"]
        assert REFRESH not in body.decode()
        assert ACCESS not in body.decode()
        script = urllib.request.urlopen(f"http://127.0.0.1:{port}/app.js").read().decode()
        assert "Connect Gmail" in script
        assert "Disconnect" in script
        assert "data-gmail-connect" in script
        status, body, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/disconnect",
            b"{}",
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        assert status == 200
        assert REFRESH not in body.decode()
        assert json.loads(body.decode())["gmail"]["state"] == "disconnected"
        assert TokenStore(tmp_path / "tokens.bin").get(ACCOUNT_KEY) is None
    finally:
        server.shutdown()


def test_telegram_button_is_only_sent_to_the_single_owner(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    env = home / "secrets" / "telegram.env"
    env.parent.mkdir()
    env.write_text(
        "TELEGRAM_BOT_TOKEN=123:abc\nTELEGRAM_ALLOWED_USER_IDS=4242\nTELEGRAM_CHAT_ID=-100\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_SWARM_TELEGRAM_ENV", str(env))
    seen: dict[str, object] = {}

    def opener(request, timeout=30):
        del timeout
        seen["body"] = json.loads(request.data.decode())
        assert request.full_url.endswith("/sendMessage")
        assert CLIENT_SECRET not in request.full_url
        return _Response(json.dumps({"ok": True, "result": {}}).encode())

    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        Catalog(tmp_path / "connections.json"),
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
        secret_values=_values,
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        cookie = _login(port)
        status, body, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/telegram",
            b"{}",
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        assert status == 200
        assert json.loads(body.decode()) == {"ok": True}
        sent = seen["body"]
        assert sent["chat_id"] == 4242
        button = sent["reply_markup"]["inline_keyboard"][0][0]
        assert button["text"] == "Connect Gmail"
        assert button["url"] == PUBLIC_ORIGIN + "/oauth/google/gmail/start"
        assert REFRESH not in json.dumps(sent)
        env.write_text("TELEGRAM_BOT_TOKEN=123:abc\nTELEGRAM_ALLOWED_USER_IDS=4242,999\n", encoding="utf-8")
        seen.clear()
        status, body, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/telegram",
            b"{}",
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        assert status == 400
        assert b"owner" in body
        assert "body" not in seen
    finally:
        server.shutdown()


def test_revoked_refresh_token_asks_for_reconnect(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) - 10,
            "refreshed_at": 0,
            "email": EMAIL,
            "needs_reconnect": False,
        },
    )

    def opener(request, timeout=20):
        del request, timeout
        raise urllib.error.HTTPError(
            "https://oauth2.googleapis.com/token",
            400,
            "bad",
            hdrs=None,
            fp=io.BytesIO(b'{"error":"invalid_grant"}'),
        )

    try:
        ensure_fresh(store, CLIENT_ID, CLIENT_SECRET, opener, always=True)
        raise AssertionError("revoked refresh was accepted")
    except ConnectionError as exc:
        assert "again" in str(exc)
    record = store.get(ACCOUNT_KEY) or {}
    assert record.get("needs_reconnect") is True
    assert "access_token" not in record
    shown = public_status(store, CLIENT_ID, CLIENT_SECRET, opener, refresh=True)
    assert shown["state"] == "reconnect"
    assert shown["email"] == EMAIL
    assert REFRESH not in json.dumps(shown)
    fresh = TokenStore(tmp_path / "other.bin")
    fresh.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) - 10,
            "refreshed_at": 0,
            "email": EMAIL,
            "needs_reconnect": False,
        },
    )

    def renewed(request, timeout=20):
        del request, timeout
        return _Response(json.dumps({"access_token": "access-new", "expires_in": 3600}).encode())

    assert ensure_fresh(fresh, CLIENT_ID, CLIENT_SECRET, renewed, always=True) == "access-new"
    assert fresh.get(ACCOUNT_KEY)["refresh_token"] == REFRESH
    assert "access-new".encode() not in (tmp_path / "other.bin").read_bytes()


def test_send_and_delete_wait_for_the_existing_approval(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["general"]
    catalog.save()
    catalog.account_ready = lambda ident: ident == "gmail"
    calls: list[str] = []

    def opener(request, timeout=20):
        del timeout
        calls.append(request.full_url)
        if request.full_url.endswith("/messages/send"):
            return _Response(json.dumps({"id": "sent-1"}).encode())
        if "/trash" in request.full_url:
            return _Response(json.dumps({"id": "msg-1"}).encode())
        if "/messages?" in request.full_url:
            return _Response(
                json.dumps(
                    {"messages": [{"id": "msg-1", "threadId": "th-1"}], "resultSizeEstimate": 42}
                ).encode()
            )
        if request.full_url.endswith("/labels/INBOX"):
            return _Response(json.dumps({"id": "INBOX", "messagesTotal": 120, "messagesUnread": 7}).encode())
        raise AssertionError(request.full_url)

    tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)
    blocked = tools.call("general", "gmail_send", {"to": "a@b.co", "subject": "Hello", "body": "Hi"})
    assert blocked["isError"] is True
    assert "approval required" in blocked["content"][0]["text"]
    assert not any(url.endswith("/messages/send") for url in calls)
    pending = Catalog(tmp_path / "connections.json")
    approval = next(item for item in pending.approvals.values() if item.state == "pending")
    assert approval.action == "send email Hello"
    pending.decide(approval.id, "approve")
    sent = tools.call("general", "gmail_send", {"to": "a@b.co", "subject": "Hello", "body": "Hi"})
    assert sent["isError"] is False
    assert "sent-1" in sent["content"][0]["text"]
    assert ACCESS not in sent["content"][0]["text"]
    assert CLIENT_SECRET not in sent["content"][0]["text"]
    trash = tools.call("general", "gmail_trash", {"id": "msg-1"})
    assert trash["isError"] is True
    assert not any("/trash" in url for url in calls)
    listed = tools.call("general", "gmail_search", {"query": "newer_than:2d", "limit": 5})
    assert listed["isError"] is False
    body = json.loads(listed["content"][0]["text"])
    assert body["messages"][0]["id"] == "msg-1"
    assert body["resultSizeEstimate"] == 42
    assert body["resultSizeEstimateMeaning"] == "estimate, may be capped"
    counted = tools.call("general", "gmail_count", {})
    assert counted["isError"] is False
    counts = json.loads(counted["content"][0]["text"])
    assert counts == {"label": "INBOX", "messagesTotal": 120, "messagesUnread": 7}
    captain = tools.call("captain-first-mate", "gmail_search", {"query": "in:inbox"})
    assert captain["isError"] is True
    assert "captain" in captain["content"][0]["text"]


def test_profile_sync_skips_captain_and_keeps_other_servers(tmp_path: Path):
    home = _home(tmp_path)
    captain_before = (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes()
    try:
        sync_gmail_profiles(home, ["captain-first-mate"])
        raise AssertionError("captain received Gmail")
    except ConnectionError as exc:
        assert "captain" in str(exc)
    assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before
    sync_gmail_profiles(home, ["general", "developer"])
    general = (home / "config.yaml").read_text(encoding="utf-8")
    developer = (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")
    assert general.count("herdz-gmail-mcp") == 1
    assert "mode: manual" in general
    assert "--profile\n      - developer" in developer or "- developer" in developer
    assert "marker: developer" in developer
    assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before
    neighbor = set_gmail_block("mcp_servers:\n  other:\n    command: npx\n", "general", True)
    assert "command: npx" in neighbor
    assert neighbor.count("herdz-gmail-mcp") == 1
    removed = set_gmail_block(neighbor, "general", False)
    assert "command: npx" in removed
    assert "herdz-gmail" not in removed
    sync_gmail_profiles(home, ["general"])
    assert "herdz-gmail" not in (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")
    assert "marker: developer" in (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")
    bridge = (home / "bin" / "herdz-gmail-mcp").read_text(encoding="utf-8")
    assert "HERDZ_GMAIL_SOCK" in bridge
    assert REFRESH not in bridge


def test_dcr_callback_is_not_a_404(tmp_path: Path):
    code = "dcr-code"
    refresh = "dcr-refresh"

    def opener(request, timeout=15):
        del timeout
        assert request.full_url == "https://example.test/token"
        payload = json.loads(request.data.decode())
        assert payload["code"] == code
        assert payload["code_verifier"] == "verifier-1"
        return _Response(json.dumps({"access_token": "dcr-access", "refresh_token": refresh}).encode())

    TokenStore(tmp_path / "tokens.bin").put(
        "dcr:state-1",
        {
            "verifier": "verifier-1",
            "connection": "notion",
            "client_id": "dcr-client",
            "token_endpoint": "https://example.test/token",
            "resource": "https://mcp.notion.com/mcp",
            "redirect_uri": PUBLIC_ORIGIN + "/oauth/callback",
        },
    )
    (tmp_path / "home").mkdir()
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        Catalog(tmp_path / "connections.json"),
        hermes_home=tmp_path / "home",
        token_store=tmp_path / "tokens.bin",
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        status, body, headers = _http(
            port,
            "GET",
            "/oauth/callback?code=" + code + "&state=state-1",
            headers=PUBLIC_HEADERS,
        )
        assert status == 302
        assert headers["location"] == "/?conexoes=1"
        assert code not in headers["location"]
        assert refresh not in headers["location"]
        assert b"not found" not in body
        saved = TokenStore(tmp_path / "tokens.bin").get("account:notion") or {}
        assert saved.get("refresh_token") == refresh
        assert TokenStore(tmp_path / "tokens.bin").get("dcr:state-1") is None
        assert refresh.encode() not in (tmp_path / "tokens.bin").read_bytes()
        status, _body, headers = _http(port, "GET", "/oauth/callback")
        assert status == 302
        assert headers["location"].endswith("oauth=failed")
    finally:
        server.shutdown()


def test_socket_lists_tools_without_tokens(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    start_gmail_mcp(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: None, lambda *args, **kwargs: None)
    sock_path = home / "swarm-bot" / "gmail-mcp.sock"
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    assert sock_path.exists()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    client.connect(str(sock_path))
    client.sendall(b'{"profile":"general"}\n')
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    client.sendall(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
    data = b""
    while b"gmail_send" not in data:
        chunk = client.recv(65536)
        if not chunk:
            break
        data += chunk
    client.close()
    assert b"gmail_search" in data
    assert b"gmail_send" in data
    assert REFRESH.encode() not in data
    assert b"web-secret" not in data
    from hermes_swarm.gmail_mcp import probe_gmail_bridge

    assert probe_gmail_bridge(sock_path) is True


def test_blank_line_does_not_drop_the_mcp_session(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    start_gmail_mcp(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: None, lambda *args, **kwargs: None)
    sock_path = home / "swarm-bot" / "gmail-mcp.sock"
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    client.connect(str(sock_path))
    client.sendall(b'{"profile":"general"}\n\n{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n\n')
    first = b""
    while b"herdz-gmail" not in first:
        chunk = client.recv(65536)
        assert chunk
        first += chunk
    client.sendall(b'\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
    listed = b""
    while b"gmail_count" not in listed:
        chunk = client.recv(65536)
        assert chunk
        listed += chunk
    client.close()
    assert b"gmail_search" in listed
    assert b"readOnlyHint" in listed


def test_full_access_can_skip_gmail_send_confirmation(tmp_path: Path):
    from hermes_swarm.access_mode import write_access

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("approvals:\n  mode: manual\n", encoding="utf-8")
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["general"]
    catalog.save()
    calls: list[str] = []

    def opener(request, timeout=20):
        del timeout
        calls.append(request.full_url)
        return _Response(json.dumps({"id": "sent-1"}).encode())

    tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)
    write_access(home, "general", "full", True)
    blocked = tools.call("general", "gmail_send", {"to": "a@b.co", "subject": "Hello", "body": "Hi"})
    assert blocked["isError"] is True
    assert "approval required" in blocked["content"][0]["text"]
    assert not calls
    write_access(home, "general", "full", False)
    sent = tools.call("general", "gmail_send", {"to": "a@b.co", "subject": "Hello", "body": "Hi"})
    assert sent["isError"] is False
    assert calls and calls[0].endswith("/messages/send")


def test_gmail_read_uses_html_when_there_is_no_plain_part(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
            "scope": "https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["general"]
    catalog.save()
    html = "<html><style>p{color:red}</style><script>alert(1)</script><p>Hello&nbsp;there</p></html>"
    encoded = base64.urlsafe_b64encode(html.encode()).decode().rstrip("=")
    payload = {
        "snippet": "Hello",
        "payload": {
            "mimeType": "multipart/alternative",
            "parts": [{"mimeType": "text/html", "body": {"data": encoded}}],
        },
    }

    def opener(request, timeout=20):
        del request, timeout
        return _Response(json.dumps(payload).encode())

    tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)
    read = tools.call("general", "gmail_read", {"id": "msg-1"})
    body = json.loads(read["content"][0]["text"])
    assert read["isError"] is False
    assert body["text"] == "Hello there"
    assert "alert" not in body["text"]
    assert "<p>" not in body["text"]


def test_gmail_read_keeps_headers_when_the_body_is_large(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
            "scope": "https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["general"]
    catalog.save()
    huge = "x" * 30000
    encoded = base64.urlsafe_b64encode(huge.encode()).decode().rstrip("=")
    payload = {
        "snippet": "hi",
        "payload": {
            "mimeType": "text/plain",
            "body": {"data": encoded},
            "headers": [
                {"name": "From", "value": "ada@example.com"},
                {"name": "Subject", "value": "Large note"},
                {"name": "Date", "value": "Mon, 1 Dec 2026 00:00:00 +0000"},
            ],
        },
    }
    raw = json.dumps(payload).encode()
    assert len(raw) > 20000

    def opener(request, timeout=20):
        del request, timeout
        return _Response(raw)

    tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)
    read = tools.call("general", "gmail_read", {"id": "msg-1"})
    assert read["isError"] is False
    body = json.loads(read["content"][0]["text"])
    assert body["from"] == "ada@example.com"
    assert body["subject"] == "Large note"
    assert body["date"].startswith("Mon, 1 Dec 2026")
    assert len(body["text"]) <= 6000

    def broken(request, timeout=20):
        del request, timeout
        return _Response(b'{"payload": ')

    broken_tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), broken)
    failed = broken_tools.call("general", "gmail_read", {"id": "msg-1"})
    assert failed["isError"] is True
    assert "could not read" in failed["content"][0]["text"]
    assert failed["content"][0]["text"] != "{}"


def test_count_refuses_a_token_without_read_scope(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
            "scope": "openid email https://www.googleapis.com/auth/gmail.compose",
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["general"]
    catalog.save()

    def opener(request, timeout=20):
        del request, timeout
        raise AssertionError("gmail_count must not call Google when the stored scope cannot read mail")

    tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)
    counted = tools.call("general", "gmail_count", {})
    assert counted["isError"] is True
    assert "will not ask for a new permission" in counted["content"][0]["text"]
    assert "token" not in counted["content"][0]["text"].lower()

    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
            "scope": "https://www.googleapis.com/auth/gmail.readonly",
        },
    )

    def denied(request, timeout=20):
        del request, timeout
        return _Response(
            json.dumps({"error": {"code": 403, "message": "Insufficient Permission", "errors": [{"reason": "insufficientPermissions"}]}}).encode(),
            status=403,
        )

    denied_tools = GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), denied)
    again = denied_tools.call("general", "gmail_count", {})
    assert again["isError"] is True
    assert "will not ask for a new permission" in again["content"][0]["text"]


def test_panel_start_and_status_read_write_gmail_status(tmp_path: Path):
    home = _home(tmp_path)
    TokenStore(tmp_path / "tokens.bin").put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_at": int(time.time()) + 3600,
            "refreshed_at": int(time.time()),
            "email": EMAIL,
            "needs_reconnect": False,
        },
    )
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        Catalog(tmp_path / "connections.json"),
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
        secret_values=lambda _name: "",
        urlopen=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("status must not call Google")),
    )
    status_path = home / "swarm-bot" / "gmail-status.json"
    written = json.loads(status_path.read_text(encoding="utf-8"))
    assert written["state"] == "connected"
    assert written["email"] == EMAIL
    assert written["tools"] == "ok"
    assert REFRESH not in status_path.read_text(encoding="utf-8")
    status_path.unlink()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        cookie = _login(port)
        status, body, _headers = _http(port, "GET", "/api/connections", headers={"Cookie": cookie})
        assert status == 200
        assert json.loads(body.decode())["gmail"]["state"] == "connected"
        again = json.loads(status_path.read_text(encoding="utf-8"))
        assert again["email"] == EMAIL
        assert again["state"] == "connected"
    finally:
        server.shutdown()


def test_socket_speaks_newline_json(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    start_gmail_mcp(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: None, lambda *args, **kwargs: None)
    sock_path = home / "swarm-bot" / "gmail-mcp.sock"
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    client.connect(str(sock_path))
    client.sendall(b'{"profile":"general"}\n')
    client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
    line = b""
    while b"\n" not in line:
        chunk = client.recv(65536)
        assert chunk
        line += chunk
    assert b"Content-Length:" not in line
    assert b"herdz-gmail" in line
    client.sendall(b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
    listed = b""
    while b"gmail_search" not in listed:
        chunk = client.recv(65536)
        assert chunk
        listed += chunk
    client.close()
    assert listed.strip().startswith(b"{")
    assert b"\n" in listed
    assert REFRESH.encode() not in listed


def test_missing_bridge_is_not_loaded(tmp_path: Path):
    from hermes_swarm.gmail_mcp import probe_gmail_bridge

    assert probe_gmail_bridge(tmp_path / "missing.sock") is False


def test_stdio_client_lists_gmail_tools(tmp_path: Path):
    import subprocess
    import sys

    pkg = Path("/tmp/mcp-pkg")
    if not (pkg / "mcp" / "client" / "stdio.py").is_file():
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "mcp>=1.0", "-t", str(pkg)])
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    start_gmail_mcp(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: None, lambda *args, **kwargs: None)
    sock_path = home / "swarm-bot" / "gmail-mcp.sock"
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    script = Path(__file__).resolve().parents[1] / "scripts" / "herdz-gmail-mcp.py"
    code = """
import asyncio, os, sys
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp import ClientSession

async def main():
    params = StdioServerParameters(
        command=sys.argv[1],
        args=[sys.argv[2], "--profile", "general"],
        env={**os.environ, "HERDZ_GMAIL_SOCK": sys.argv[3]},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            print("\\n".join(sorted(tool.name for tool in listed.tools)))

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", code, sys.executable, str(script), str(sock_path)],
        cwd="/tmp",
        env={"PYTHONPATH": str(pkg), "PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "gmail_search" in result.stdout
    assert "gmail_send" in result.stdout
    assert REFRESH not in result.stdout + result.stderr


def test_gmail_oauth_returns_to_the_chat(tmp_path: Path):
    import sqlite3

    def opener(request, timeout=20):
        del timeout
        url = request.full_url
        if url.startswith("https://oauth2.googleapis.com/token"):
            return _Response(
                json.dumps(
                    {
                        "access_token": ACCESS,
                        "refresh_token": REFRESH,
                        "expires_in": 3600,
                        "scope": "openid email https://www.googleapis.com/auth/gmail.readonly",
                    }
                ).encode()
            )
        if url.startswith("https://www.googleapis.com/oauth2/v3/userinfo"):
            return _Response(json.dumps({"email": EMAIL, "email_verified": True}).encode())
        raise AssertionError(url)

    home = _home(tmp_path)
    connection = sqlite3.connect(home / "state.db")
    connection.execute("create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer)")
    connection.execute("create table sessions (id text primary key, source text, profile_name text)")
    connection.commit()
    connection.close()
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        Catalog(tmp_path / "connections.json"),
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
        secret_values=_values,
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        cookie = _login(port)
        body = json.dumps({"agent": "general", "return_to": {"agent": "general", "session": "swarm-general"}}).encode()
        status, payload, _headers = _http(
            port,
            "POST",
            "/api/connections/gmail/connect",
            body,
            {"Content-Type": "application/json", "Cookie": cookie, **PUBLIC_HEADERS},
        )
        assert status == 200
        state = parse_qs(urlparse(json.loads(payload.decode())["authorize_url"]).query)["state"][0]
        status, _body, headers = _http(
            port,
            "GET",
            "/oauth/google/callback?code=" + CODE + "&state=" + state,
            headers=PUBLIC_HEADERS,
        )
        assert status == 302
        assert headers["location"] == "/?chat=1&agent=general"
        rows = sqlite3.connect(home / "state.db").execute("select role, content from messages").fetchall()
        text = " ".join(item[1] for item in rows)
        assert f"Gmail connected ({EMAIL}). You can ask about your email now." in text
        status_file = json.loads((home / "swarm-bot" / "gmail-status.json").read_text(encoding="utf-8"))
        assert status_file["state"] == "connected"
        assert status_file["email"] == EMAIL
        assert status_file["tools"] == "ok"
        assert "Connected, but agent tools not loading" in (Path(__file__).resolve().parents[1] / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
    finally:
        server.shutdown()


def test_callback_refuses_a_reused_state(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.bin")
    from hermes_swarm.gmail_connect import begin_gmail

    url = begin_gmail(store, CLIENT_ID, CLIENT_SECRET, PUBLIC_ORIGIN + "/oauth/google/callback")
    state = parse_qs(urlparse(url).query)["state"][0]

    def opener(request, timeout=20):
        del timeout
        if request.full_url.startswith("https://oauth2.googleapis.com/token"):
            return _Response(
                json.dumps(
                    {
                        "access_token": ACCESS,
                        "refresh_token": REFRESH,
                        "expires_in": 3600,
                        "scope": "https://www.googleapis.com/auth/gmail.readonly",
                    }
                ).encode()
            )
        return _Response(json.dumps({"email": EMAIL, "email_verified": True}).encode())

    finish_gmail(store, CLIENT_ID, CLIENT_SECRET, CODE, state, PUBLIC_ORIGIN + "/oauth/google/callback", opener, tmp_path)
    assert not (tmp_path / "google_token.json").exists()
    try:
        finish_gmail(store, CLIENT_ID, CLIENT_SECRET, CODE, state, PUBLIC_ORIGIN + "/oauth/google/callback", opener, tmp_path)
        raise AssertionError("state was reused")
    except ConnectionError:
        refused = True
    assert refused
