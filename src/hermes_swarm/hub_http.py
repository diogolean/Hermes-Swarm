"""HTTP adapter for /mcp and /captains.

/mcp speaks MCP Streamable HTTP. /captains is the outbound connector: register,
long-poll, task updates, and a websocket upgrade. Both require a bearer token.
The panel session cookie is not accepted here, so a browser login does not
authorize a machine client.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from urllib.parse import urlparse

from hermes_swarm.captain_ws import accept_value, serve_socket
from hermes_swarm.mcp_hub import SUPPORTED_PROTOCOLS, HubContext, respond, rpc_error
from hermes_swarm.mcp_tokens import scrub
from hermes_swarm.public_origin import PUBLIC_ORIGIN, TAILSCALE_ORIGIN, request_origin

_sessions_lock = threading.Lock()
_MAX_BODY = 200_000


def dispatch_hub(handler, method: str) -> None:
    path = urlparse(handler.path).path
    try:
        if path == "/mcp":
            _mcp(handler, method)
            return
        if path.startswith("/captains"):
            _captains(handler, method, path)
            return
        handler._send(404, b"not found", "text/plain")
    except ValueError as exc:
        _fail(handler, 400, scrub(str(exc))[:240])
    except Exception as exc:
        _fail(handler, 500, scrub(str(exc))[:240] or "hub failed")


def panel_tokens_view(handler) -> None:
    origin = request_origin(handler.headers)
    handler._json(
        200,
        {
            "public_mcp": PUBLIC_ORIGIN + "/mcp",
            "tailscale_mcp": TAILSCALE_ORIGIN + "/mcp",
            "current_origin": origin,
            "tokens": handler.mcp_tokens.list_public(),
        },
    )


def panel_tokens_create(handler) -> None:
    from hermes_swarm.bot_ui import BotUIError

    body = handler._read_json()
    try:
        created = handler.mcp_tokens.create(str(body.get("name") or ""), str(body.get("scope") or "readonly"))
    except ValueError as exc:
        raise BotUIError(str(exc)) from exc
    handler._json(201, created)


def panel_tokens_revoke(handler, token_id: str) -> None:
    from hermes_swarm.bot_ui import BotUIError

    try:
        handler.mcp_tokens.revoke(token_id)
    except ValueError as exc:
        raise BotUIError(str(exc)) from exc
    handler._json(200, {"ok": True})


def panel_captains_view(handler) -> None:
    handler._json(200, handler.captain_hub.snapshot())


def panel_captains_dispatch(handler) -> None:
    from hermes_swarm.bot_ui import BotUIError

    body = handler._read_json()
    try:
        task = handler.captain_hub.enqueue(
            str(body.get("captain") or ""),
            str(body.get("prompt") or ""),
            str(body.get("title") or ""),
        )
    except ValueError as exc:
        raise BotUIError(str(exc)) from exc
    handler._json(201, {"task": task})


def _bearer(handler) -> str:
    header = handler.headers.get("Authorization") or ""
    if header[:7].lower() != "bearer ":
        return ""
    return header[7:].strip()


def _auth(handler, *, full: bool):
    record = handler.mcp_tokens.authenticate(_bearer(handler))
    if record is None:
        _fail(handler, 401, "bearer token required")
        return None
    if full and record.get("scope") != "full":
        _fail(handler, 403, "this token is read-only")
        return None
    return record


def _fail(handler, status: int, message: str) -> None:
    extra = {"WWW-Authenticate": 'Bearer realm="herdz"'} if status == 401 else None
    handler._json(status, {"error": message}, extra)


def _read_body(handler) -> bytes:
    length = int(handler.headers.get("Content-Length") or "0")
    if length < 0 or length > _MAX_BODY:
        raise ValueError("request is too large")
    return handler.rfile.read(length) if length else b""


def _mcp(handler, method: str) -> None:
    if method == "DELETE":
        record = _auth(handler, full=False)
        if record is None:
            return
        session_id = handler.headers.get("Mcp-Session-Id") or ""
        with _sessions_lock:
            current = handler.mcp_sessions.get(session_id)
            if session_id and current and current.get("token_id") == record["id"]:
                handler.mcp_sessions.pop(session_id, None)
        handler._send(204, b"", "application/json")
        return
    if method == "GET":
        record = _auth(handler, full=False)
        if record is None:
            return
        _sse_comments(handler, record)
        return
    if method != "POST":
        handler._send(405, b"method not allowed", "text/plain", {"Allow": "GET, POST, DELETE, OPTIONS"})
        return
    record = _auth(handler, full=False)
    if record is None:
        return
    session_id = (handler.headers.get("Mcp-Session-Id") or "").strip()
    if session_id:
        with _sessions_lock:
            current = handler.mcp_sessions.get(session_id)
        if current is None or current.get("token_id") != record["id"]:
            handler._json(404, {"error": "session not found"})
            return
    protocol = (handler.headers.get("MCP-Protocol-Version") or "").strip()
    if protocol and protocol not in SUPPORTED_PROTOCOLS:
        handler._json(400, {"error": "unsupported MCP protocol version"})
        return
    try:
        payload = json.loads(_read_body(handler).decode() or "{}")
    except json.JSONDecodeError:
        _rpc(handler, rpc_error(None, -32700, "parse error"), status=400)
        return
    ctx = _context(handler, record)
    if isinstance(payload, list):
        responses = []
        extra: dict[str, str] = {}
        for item in payload:
            if not isinstance(item, dict):
                responses.append(rpc_error(None, -32600, "invalid request"))
                continue
            response = respond(item, scope=str(record.get("scope") or ""), ctx=ctx)
            if response is not None:
                responses.append(response)
            extra.update(_remember_initialize(handler, record, item, response))
        if not responses:
            handler._send(202, b"", "application/json", extra)
            return
        _rpc(handler, responses, extra=extra)
        return
    if not isinstance(payload, dict):
        _rpc(handler, rpc_error(None, -32600, "invalid request"), status=400)
        return
    response = respond(payload, scope=str(record.get("scope") or ""), ctx=ctx)
    extra = _remember_initialize(handler, record, payload, response)
    if response is None:
        handler._send(202, b"", "application/json", extra)
        return
    _rpc(handler, response, extra=extra)


def _remember_initialize(handler, record: dict, request: dict, response: dict | None) -> dict[str, str]:
    if not isinstance(request, dict) or request.get("method") != "initialize" or not isinstance(response, dict):
        return {}
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    protocol = str(result.get("protocolVersion") or SUPPORTED_PROTOCOLS[-1])
    session_id = "mcp_" + secrets.token_hex(16)
    with _sessions_lock:
        if len(handler.mcp_sessions) > 200:
            handler.mcp_sessions.clear()
        handler.mcp_sessions[session_id] = {"token_id": record["id"], "protocol": protocol}
    return {"Mcp-Session-Id": session_id, "MCP-Protocol-Version": protocol}


def _rpc(handler, payload, *, status: int = 200, extra: dict | None = None) -> None:
    body = json.dumps(payload).encode()
    accept = (handler.headers.get("Accept") or "").lower()
    headers = dict(extra or {})
    if "text/event-stream" in accept and "application/json" not in accept:
        frame = b"event: message\ndata: " + body + b"\n\n"
        handler._send(
            status,
            frame,
            "text/event-stream",
            {**headers, "X-Accel-Buffering": "no"},
            cache="no-cache, no-transform",
        )
        return
    handler._send(status, body, "application/json", headers)


def _sse_comments(handler, record: dict) -> None:
    """Hold a server-sent stream of comments. HERDZ does not push server requests."""
    del record
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache, no-transform")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Connection", "keep-alive")
    for key, value in handler._cors().items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.close_connection = True
    try:
        while True:
            handler.wfile.write(b": herdz\n\n")
            handler.wfile.flush()
            time.sleep(15)
    except Exception:
        return


def _captains(handler, method: str, path: str) -> None:
    if path == "/captains/ws" and method == "GET":
        _websocket(handler)
        return
    if method != "POST":
        handler._send(405, b"method not allowed", "text/plain", {"Allow": "POST, OPTIONS"})
        return
    record = _auth(handler, full=True)
    if record is None:
        return
    try:
        body = json.loads(_read_body(handler).decode() or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("expected an object") from exc
    if not isinstance(body, dict):
        raise ValueError("expected an object")
    token_id = str(record.get("id") or "")
    if path == "/captains/register":
        registered = handler.captain_hub.register(
            token_id,
            str(body.get("name") or ""),
            str(body.get("machine") or ""),
            body.get("capabilities") or [],
        )
        handler._json(200, {"captain": registered, "poll_path": "/captains/poll", "websocket_path": "/captains/ws"})
        return
    if path == "/captains/poll":
        tasks = handler.captain_hub.poll(
            str(body.get("captain_id") or ""),
            token_id,
            float(body.get("wait") or 20),
        )
        handler._json(200, {"tasks": tasks})
        return
    parts = path.strip("/").split("/")
    if len(parts) == 3 and parts[0] == "captains" and parts[1] == "tasks":
        updated = handler.captain_hub.update(
            str(body.get("captain_id") or ""),
            token_id,
            parts[2],
            str(body.get("status") or ""),
            str(body.get("result") or ""),
            str(body.get("log") or ""),
        )
        handler._json(200, {"task": updated})
        return
    handler._json(404, {"error": "not found"})


def _websocket(handler) -> None:
    upgrade = (handler.headers.get("Upgrade") or "").lower()
    if "websocket" not in upgrade:
        handler._send(426, b"upgrade required", "text/plain", {"Upgrade": "websocket"})
        return
    record = _auth(handler, full=True)
    if record is None:
        return
    key = (handler.headers.get("Sec-WebSocket-Key") or "").strip()
    if not key:
        handler._send(400, b"missing websocket key", "text/plain")
        return
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_value(key))
    handler.end_headers()
    handler.close_connection = True
    serve_socket(handler.connection, handler.captain_hub, record)


def _context(handler, record: dict) -> HubContext:
    # Read the raw function. Instance access would bind it and pass the handler.
    answer = getattr(type(handler), "hub_answer", None)
    if answer is None:
        answer = lambda agent, message, handler=handler: _default_answer(handler, agent, message)
    return HubContext(
        directory=handler.directory,
        home=getattr(handler, "hermes_home", None),
        captains=handler.captain_hub,
        token=record,
        answer=answer,
    )


def _default_answer(handler, agent, message: str) -> dict:
    from hermes_swarm.bot_ui import answer_agent

    opener = getattr(handler, "urlopen", None)
    import urllib.request

    return answer_agent(
        handler.directory,
        getattr(handler, "hermes_home", None),
        agent,
        message,
        api_base=handler.api_base,
        api_key=handler.api_key,
        opener=opener or urllib.request.urlopen,
        session_key=f"panel:{agent.id}",
    )
