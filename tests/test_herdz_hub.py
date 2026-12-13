"""Public origin, MCP hub, captain connector, and the tunnel installer."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.captain_ws import accept_value, read_frame
from hermes_swarm.mcp_tokens import TokenStore
from hermes_swarm.paths import repo_root
from hermes_swarm.public_origin import PUBLIC_ORIGIN, TAILSCALE_ORIGIN, request_origin, session_cookie


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _start(tmp_path: Path, answer=None):
    home = tmp_path / "hermes"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=home,
    )
    if answer is not None:
        server.RequestHandlerClass.hub_answer = answer
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _login(port: int, headers: dict | None = None) -> str:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
        headers=headers or {},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        cookie = response.headers.get("Set-Cookie") or ""
    return cookie


def _json(port: int, path: str, payload: dict | None = None, *, method: str = "POST", headers: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method=method,
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            raw = response.read().decode()
            return response.status, json.loads(raw or "null"), response.headers
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            body = json.loads(raw or "null")
        except json.JSONDecodeError:
            body = raw
        return exc.code, body, exc.headers


def _rpc(port: int, token: str, message: dict, *, session: str = "", accept: str = "application/json, text/event-stream"):
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
    }
    if session:
        headers["Mcp-Session-Id"] = session
    return _json(port, "/mcp", message, headers=headers)


def test_origin_allowlist_and_secure_cookie():
    public = _Headers({"Host": "herdz.diogolean.com", "X-Forwarded-Proto": "https"})
    tail = _Headers({"X-Forwarded-Host": "hermes-swarm.tail4bd83a.ts.net:8443", "X-Forwarded-Proto": "https"})
    evil = _Headers({"Host": "evil.example", "X-Forwarded-Proto": "https"})
    assert request_origin(public) == PUBLIC_ORIGIN
    assert request_origin(tail) == TAILSCALE_ORIGIN
    assert request_origin(evil) == "http://127.0.0.1:9120"
    secure = session_cookie("abc", https=True)
    assert "Secure" in secure
    assert "HttpOnly" in secure
    assert "SameSite=Lax" in secure
    assert "Max-Age=2592000" in secure
    plain = session_cookie("abc", https=False)
    assert "Secure" not in plain
    assert "Max-Age=2592000" in plain
    cleared = session_cookie("", https=True, clear=True)
    assert cleared.startswith("hsb=;")
    assert "Max-Age=0" in cleared
    assert "Secure" in cleared


def test_token_is_hashed_and_shown_once(tmp_path: Path):
    store = TokenStore(tmp_path / "mcp-tokens.json")
    created = store.create("t3code", "read-only")
    assert created["token"].startswith("herdz_")
    assert created["scope"] == "readonly"
    saved = (tmp_path / "mcp-tokens.json").read_text(encoding="utf-8")
    assert created["token"] not in saved
    assert oct((tmp_path / "mcp-tokens.json").stat().st_mode & 0o777) == "0o600"
    assert store.authenticate(created["token"])["id"] == created["id"]
    store.revoke(created["id"])
    assert store.authenticate(created["token"]) is None
    listed = store.list_public()
    assert listed[0]["revoked_at"]
    assert "token" not in listed[0]


def test_panel_proxy_cookie_cors_and_cache_bust(tmp_path: Path):
    server, port = _start(tmp_path)
    cookie = _login(
        port,
        {"Host": "herdz.diogolean.com", "X-Forwarded-Proto": "https", "Origin": PUBLIC_ORIGIN},
    )
    assert "Secure" in cookie
    assert "Max-Age=2592000" in cookie
    assert cookie.split(";", 1)[0].startswith("hsb=")
    status, body, headers = _json(port, "/api/agents", method="GET", headers={"Cookie": cookie.split(";", 1)[0], "Origin": PUBLIC_ORIGIN})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == PUBLIC_ORIGIN
    status, _body, headers = _json(port, "/api/agents", method="GET", headers={"Cookie": cookie.split(";", 1)[0], "Origin": "https://evil.example"})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") is None
    status, _body, headers = _json(port, "/mcp")
    assert status == 401
    assert "Bearer" in (headers.get("WWW-Authenticate") or "")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/version", timeout=5) as response:
        build = json.loads(response.read().decode())["build"]
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
        page = response.read().decode()
    assert f"/app.js?v={build}" in page
    assert f"/app.css?v={build}" in page
    assert "HERDZ MCP hub" in page
    assert 'id="captains"' in page
    options = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        method="OPTIONS",
        headers={"Origin": TAILSCALE_ORIGIN},
    )
    with urllib.request.urlopen(options, timeout=5) as response:
        assert response.status == 204
        assert response.headers.get("Access-Control-Allow-Origin") == TAILSCALE_ORIGIN
        assert "Authorization" in (response.headers.get("Access-Control-Allow-Headers") or "")
    server.shutdown()


def test_mcp_scopes_and_captain_dispatch(tmp_path: Path):
    seen: list[str] = []

    def answer(agent, message):
        seen.append(message)
        return {"reply": "pong", "model": "test", "session": agent.id}

    server, port = _start(tmp_path, answer)
    cookie = _login(port).split(";", 1)[0]
    status, created, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "borg", "scope": "readonly"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    assert status == 201
    readonly = created["token"]
    status, full_row, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "t3code", "scope": "full"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    full = full_row["token"]
    status, init, headers = _rpc(port, readonly, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
    assert status == 200
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == "herdz"
    session = headers.get("Mcp-Session-Id")
    assert session
    status, listed, _headers = _rpc(port, readonly, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session=session)
    names = [tool["name"] for tool in listed["result"]["tools"]]
    assert "list_agents" in names
    assert "send_agent_message" not in names
    status, agents, _headers = _rpc(port, readonly, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_agents", "arguments": {}}}, session=session)
    payload = json.loads(agents["result"]["content"][0]["text"])
    assert any(item["id"] == "general" for item in payload["agents"])
    status, denied, _headers = _rpc(port, readonly, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "send_agent_message", "arguments": {"agent_id": "general", "message": "hi"}}})
    assert denied["result"]["isError"] is True
    status, sent, _headers = _rpc(port, full, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "send_agent_message", "arguments": {"agent_id": "general", "message": "hello from mcp"}}})
    assert json.loads(sent["result"]["content"][0]["text"])["reply"] == "pong"
    assert seen == ["hello from mcp"]
    status, missing, _headers = _rpc(port, "herdz_not-a-real-token", {"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}})
    assert status == 401
    status, _body, _headers = _json(
        port,
        f"/api/mcp-tokens/{full_row['id']}/revoke",
        {},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    assert status == 200
    status, _body, _headers = _rpc(port, full, {"jsonrpc": "2.0", "id": 7, "method": "ping", "params": {}})
    assert status == 401
    status, replacement, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "t3code", "scope": "full"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    assert status == 201
    fresh = replacement["token"]
    status, registered, _headers = _rpc(
        port,
        fresh,
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "register_captain", "arguments": {"name": "captao", "machine": "wsl", "capabilities": ["omp"]}}},
    )
    captain = json.loads(registered["result"]["content"][0]["text"])["captain"]
    assert captain["name"] == "captao"
    status, dispatched, _headers = _rpc(
        port,
        fresh,
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "dispatch_captain_task", "arguments": {"captain": "captao", "prompt": "run the check"}}},
    )
    task = json.loads(dispatched["result"]["content"][0]["text"])["task"]
    assert task["status"] == "queued"
    status, polled, _headers = _json(
        port,
        "/captains/poll",
        {"captain_id": captain["id"], "wait": 1},
        headers={"Authorization": f"Bearer {fresh}", "Content-Type": "application/json"},
    )
    assert status == 200
    assert polled["tasks"][0]["id"] == task["id"]
    assert polled["tasks"][0]["status"] == "running"
    status, updated, _headers = _json(
        port,
        f"/captains/tasks/{task['id']}",
        {"captain_id": captain["id"], "status": "done", "result": "ok", "log": "line"},
        headers={"Authorization": f"Bearer {fresh}", "Content-Type": "application/json"},
    )
    assert updated["task"]["status"] == "done"
    status, view, _headers = _json(port, "/api/captains", method="GET", headers={"Cookie": cookie})
    assert view["captains"][0]["name"] == "captao"
    assert any(item["status"] == "done" for item in view["tasks"])
    status, _body, _headers = _json(
        port,
        "/captains/poll",
        {"captain_id": captain["id"], "wait": 1},
        headers={"Authorization": f"Bearer {readonly}", "Content-Type": "application/json"},
    )
    assert status == 403
    server.shutdown()


def test_sse_only_accept_and_unknown_session(tmp_path: Path):
    server, port = _start(tmp_path)
    cookie = _login(port).split(";", 1)[0]
    status, created, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "stream", "scope": "readonly"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    token = created["token"]
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.headers.get("Content-Type", "").startswith("text/event-stream")
        assert "X-Accel-Buffering" in response.headers
        body = response.read().decode()
    assert body.startswith("event: message")
    assert '"result": {}' in body.replace(" ", "") or '"result":{}' in body.replace(" ", "")
    status, missing, _headers = _rpc(
        port,
        token,
        {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
        session="mcp_missing",
    )
    assert status == 404
    server.shutdown()


def test_captain_websocket(tmp_path: Path):
    server, port = _start(tmp_path)
    cookie = _login(port).split(";", 1)[0]
    status, created, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "ws-cap", "scope": "full"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    token = created["token"]
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET /captains/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n"
            f"\r\n"
        ).encode()
    )
    prelude = b""
    while b"\r\n\r\n" not in prelude:
        prelude += sock.recv(1024)
    head = prelude.decode()
    assert "101" in head.split("\r\n", 1)[0]
    assert accept_value(key) in head
    _client_text(sock, {"type": "hello", "name": "devbox", "machine": "cloud", "capabilities": ["shell"]})
    ready = json.loads(read_frame(sock)[1].decode())
    assert ready["type"] == "ready"
    status, _task, _headers = _json(
        port,
        "/api/captains/dispatch",
        {"captain": "devbox", "prompt": "say hi"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    assert status == 201
    delivered = {}
    for _ in range(5):
        opcode, payload = read_frame(sock)
        if opcode != 1:
            continue
        message = json.loads(payload.decode())
        if message.get("type") == "task":
            delivered = message
            break
    assert delivered.get("prompt") == "say hi"
    _client_text(sock, {"type": "status", "id": delivered["id"], "status": "done", "result": "hi"})
    ack = json.loads(read_frame(sock)[1].decode())
    assert ack["status"] == "done"
    sock.close()
    server.shutdown()


def _client_text(sock: socket.socket, payload: dict) -> None:
    body = json.dumps(payload).encode()
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(body))
    header = bytearray([0x81, 0x80 | len(body)])
    if len(body) >= 126:
        header = bytearray([0x81, 0x80 | 126]) + struct.pack("!H", len(body))
    sock.sendall(bytes(header) + mask + masked)


def test_connector_long_poll_roundtrip(tmp_path: Path):
    server, port = _start(tmp_path)
    cookie = _login(port).split(";", 1)[0]
    status, created, _headers = _json(
        port,
        "/api/mcp-tokens",
        {"name": "captao", "scope": "full"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    token = created["token"]
    env = os.environ.copy()
    env.update(
        {
            "HERDZ_URL": f"http://127.0.0.1:{port}",
            "HERDZ_TOKEN": token,
            "HERDZ_NAME": "captao",
            "HERDZ_MACHINE": "wsl",
            "HERDZ_CAPABILITIES": "omp,alert",
            "HERDZ_TRANSPORT": "poll",
            "HERDZ_POLL_SECONDS": "8",
            "HERDZ_ONCE": "1",
            "HERDZ_EXEC": "python3 -c 'import sys; sys.stdout.write(sys.stdin.read())'",
        }
    )
    proc = subprocess.Popen(
        ["python3", str(repo_root() / "connectors" / "herdz_captain.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    captain_id = ""
    for _ in range(40):
        status, view, _headers = _json(port, "/api/captains", method="GET", headers={"Cookie": cookie})
        if view["captains"]:
            captain_id = view["captains"][0]["id"]
            break
        threading.Event().wait(0.1)
    assert captain_id
    status, _body, _headers = _json(
        port,
        "/api/captains/dispatch",
        {"captain": captain_id, "prompt": "from-panel"},
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    assert status == 201
    stdout, stderr = proc.communicate(timeout=20)
    assert proc.returncode == 0
    assert token not in stdout
    assert token not in stderr
    assert "from-panel" not in stderr
    status, view, _headers = _json(port, "/api/captains", method="GET", headers={"Cookie": cookie})
    done = next(item for item in view["tasks"] if item["status"] == "done")
    assert "from-panel" in done["result"]
    server.shutdown()


def test_cloudflared_script_does_not_echo_the_token(tmp_path: Path):
    token = "example-cloudflare-tunnel-token"
    env = os.environ.copy()
    env.update(
        {
            "CLOUDFLARE_TUNNEL_TOKEN": token,
            "HERDZ_SECRETS_DIR": str(tmp_path / "secrets"),
            "HERDZ_UNIT_PATH": str(tmp_path / "cloudflared-herdz.service"),
            "HERDZ_SKIP_INSTALL": "1",
            "HERDZ_SKIP_SYSTEMCTL": "1",
            "HERDZ_CLOUDFLARED_BIN": "/usr/bin/cloudflared",
        }
    )
    script = repo_root() / "deploy" / "oracle" / "install-cloudflared.sh"
    first = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stderr
    assert token not in first.stdout
    assert token not in first.stderr
    env_file = (tmp_path / "secrets" / "cloudflared.env").read_text(encoding="utf-8")
    assert env_file == f"TUNNEL_TOKEN={token}\n"
    assert oct((tmp_path / "secrets" / "cloudflared.env").stat().st_mode & 0o777) == "0o600"
    unit = (tmp_path / "cloudflared-herdz.service").read_text(encoding="utf-8")
    assert token not in unit
    assert "EnvironmentFile=" in unit
    assert "127.0.0.1:9120" not in unit
    assert "--token" not in unit
    second = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
    assert second.returncode == 0
    assert "unchanged" in second.stdout
    assert token not in second.stdout
    bare = env.copy()
    bare.pop("CLOUDFLARE_TUNNEL_TOKEN")
    bare["HERDZ_SECRETS_DIR"] = str(tmp_path / "empty")
    bare["HERDZ_UNIT_PATH"] = str(tmp_path / "missing.service")
    missing = subprocess.run(["bash", str(script)], env=bare, capture_output=True, text=True, check=False)
    assert missing.returncode == 2
    assert token not in missing.stderr
    text = script.read_text(encoding="utf-8")
    assert "10.0.0.30" in text
