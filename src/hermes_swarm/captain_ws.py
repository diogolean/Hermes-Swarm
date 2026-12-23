"""Minimal RFC 6455 websocket for the captain connector.

Server frames are unmasked. Client frames must be masked. The connector
falls back to HTTPS long-poll when the upgrade is refused.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import time

from hermes_swarm.captains import CaptainHub
from hermes_swarm.mcp_tokens import scrub

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def accept_value(key: str) -> str:
    digest = hashlib.sha1((key.strip() + _GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        part = sock.recv(size - len(chunks))
        if not part:
            raise ConnectionError("socket closed")
        chunks.extend(part)
    return bytes(chunks)


def read_frame(sock: socket.socket) -> tuple[int, bytes]:
    first, second = _read_exact(sock, 2)
    opcode = first & 0x0F
    masked = (second & 0x80) != 0
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(sock, 8))[0]
    if length > 1_000_000:
        raise ValueError("websocket frame is too large")
    mask = _read_exact(sock, 4) if masked else b""
    payload = _read_exact(sock, length) if length else b""
    if mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return opcode, payload


def write_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | (opcode & 0x0F)])
    size = len(payload)
    if size < 126:
        header.append(size)
    elif size < 65536:
        header.append(126)
        header.extend(struct.pack("!H", size))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", size))
    sock.sendall(bytes(header) + payload)


def _send_json(sock: socket.socket, payload: dict) -> None:
    write_frame(sock, 1, json.dumps(payload).encode())


def serve_socket(sock: socket.socket, hub: CaptainHub, token: dict) -> None:
    """Block until the captain disconnects. The HTTP handler calls this after 101."""
    sock.settimeout(20)
    captain_id = ""
    last_persist = 0.0
    try:
        opcode, payload = read_frame(sock)
        if opcode != 1:
            return
        message = json.loads(payload.decode())
        if not isinstance(message, dict) or message.get("type") != "hello":
            _send_json(sock, {"type": "error", "error": "expected hello"})
            return
        try:
            registered = hub.register(
                str(token.get("id") or ""),
                str(message.get("name") or ""),
                str(message.get("machine") or ""),
                message.get("capabilities") or [],
            )
        except ValueError as exc:
            _send_json(sock, {"type": "error", "error": str(exc)})
            return
        captain_id = registered["id"]
        _send_json(sock, {"type": "ready", "captain_id": captain_id})
        sock.settimeout(1.0)
        while True:
            try:
                opcode, payload = read_frame(sock)
            except socket.timeout:
                opcode, payload = 0, b""
            if opcode == 8:
                return
            if opcode == 9:
                write_frame(sock, 10, payload)
            elif opcode == 1 and payload:
                _handle_text(sock, hub, token, captain_id, payload)
            now = time.time()
            for task in hub.take_ready(captain_id, str(token.get("id") or "")):
                _send_json(
                    sock,
                    {
                        "type": "task",
                        "id": task["id"],
                        "title": task["title"],
                        "prompt": task["prompt"],
                    },
                )
            if now - last_persist > 15:
                hub.touch(captain_id, str(token.get("id") or ""), persist=True)
                last_persist = now
    except Exception:
        return


def _handle_text(sock: socket.socket, hub: CaptainHub, token: dict, captain_id: str, payload: bytes) -> None:
    try:
        message = json.loads(payload.decode())
    except json.JSONDecodeError:
        return
    if not isinstance(message, dict):
        return
    kind = str(message.get("type") or "")
    if kind == "ping":
        _send_json(sock, {"type": "pong"})
        return
    if kind != "status":
        return
    try:
        updated = hub.update(
            captain_id,
            str(token.get("id") or ""),
            str(message.get("id") or ""),
            str(message.get("status") or ""),
            scrub(str(message.get("result") or "")),
            scrub(str(message.get("log") or "")),
        )
    except ValueError as exc:
        _send_json(sock, {"type": "error", "error": str(exc)})
        return
    _send_json(sock, {"type": "ack", "id": updated["id"], "status": updated["status"]})
