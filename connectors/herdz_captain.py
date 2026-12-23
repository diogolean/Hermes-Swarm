#!/usr/bin/env python3
"""Outbound HERDZ captain connector.

Runs next to a captain harness (WSL, a DevBox, firstmate). It dials HERDZ
over HTTPS. HERDZ never opens a connection to the machine, so NAT and WSL
need no port forward.

The token stays in the HERDZ_TOKEN environment variable. Do not pass it as
an argument: process listings show arguments. The child process that runs a
task does not inherit HERDZ_TOKEN.

Environment:
  HERDZ_URL            https://herdz.diogolean.com or the Tailscale origin
  HERDZ_TOKEN          bearer token from HERDZ Settings (full scope)
  HERDZ_NAME           captain name, for example captao
  HERDZ_MACHINE        short machine label
  HERDZ_CAPABILITIES   comma-separated, for example omp,alert
  HERDZ_EXEC           command that reads the task JSON on stdin
  HERDZ_TRANSPORT      auto, poll, or ws (default auto)
  HERDZ_POLL_SECONDS   long-poll wait, 1 to 25 (default 20)
  HERDZ_ONCE           1 exits after one poll
  HERDZ_ALERT_CMD      optional local command when a task arrives
"""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse


def main() -> int:
    if "--token" in sys.argv or any(arg.startswith("--token=") for arg in sys.argv):
        print("Pass the token in HERDZ_TOKEN, not on the command line.", file=sys.stderr)
        return 2
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__.strip())
        return 0
    base = (os.environ.get("HERDZ_URL") or "").rstrip("/")
    token = os.environ.get("HERDZ_TOKEN") or ""
    name = os.environ.get("HERDZ_NAME") or ""
    if not base or not token or not name:
        print("HERDZ_URL, HERDZ_TOKEN, and HERDZ_NAME are required.", file=sys.stderr)
        return 2
    if not token.startswith("herdz_"):
        print("HERDZ_TOKEN must be a HERDZ bearer token.", file=sys.stderr)
        return 2
    machine = os.environ.get("HERDZ_MACHINE") or ""
    capabilities = [part.strip() for part in (os.environ.get("HERDZ_CAPABILITIES") or "").split(",") if part.strip()]
    transport = (os.environ.get("HERDZ_TRANSPORT") or "auto").strip().lower()
    once = os.environ.get("HERDZ_ONCE") == "1"
    try:
        wait = max(1.0, min(float(os.environ.get("HERDZ_POLL_SECONDS") or "20"), 25.0))
    except ValueError:
        wait = 20.0
    try:
        registered = _post(base, token, "/captains/register", {"name": name, "machine": machine, "capabilities": capabilities})
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    captain_id = str((registered.get("captain") or {}).get("id") or "")
    if not captain_id:
        print("HERDZ did not return a captain id.", file=sys.stderr)
        return 1
    print(f"registered {name} {captain_id}", flush=True)
    if transport in {"auto", "ws"}:
        try:
            return _run_ws(base, token, name, machine, capabilities, once)
        except Exception as exc:
            if transport == "ws":
                print(f"websocket failed: {exc}", file=sys.stderr)
                return 1
            print("websocket unavailable, using long-poll", flush=True)
    return _run_poll(base, token, captain_id, wait, once)


def _run_poll(base: str, token: str, captain_id: str, wait: float, once: bool) -> int:
    while True:
        try:
            payload = _post(base, token, "/captains/poll", {"captain_id": captain_id, "wait": wait})
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        tasks = payload.get("tasks") or []
        for task in tasks:
            _finish_http(base, token, captain_id, task)
        if once:
            return 0


def _finish_http(base: str, token: str, captain_id: str, task: dict) -> None:
    task_id = str(task.get("id") or "")
    _maybe_alert(task_id)
    status, result, log = _execute(task)
    try:
        _post(
            base,
            token,
            f"/captains/tasks/{task_id}",
            {"captain_id": captain_id, "status": status, "result": result, "log": log},
        )
    except RuntimeError as exc:
        print(f"task {task_id} report failed: {exc}", file=sys.stderr)
        return
    print(f"task {task_id} {status}", flush=True)


def _execute(task: dict) -> tuple[str, str, str]:
    command = os.environ.get("HERDZ_EXEC") or ""
    task_id = str(task.get("id") or "")
    if not command:
        return "error", "", "HERDZ_EXEC is not set"
    env = {key: value for key, value in os.environ.items() if key != "HERDZ_TOKEN"}
    env["HERDZ_TASK_ID"] = task_id
    try:
        completed = subprocess.run(
            command,
            input=json.dumps({"id": task_id, "title": task.get("title") or "", "prompt": task.get("prompt") or ""}),
            text=True,
            shell=True,
            capture_output=True,
            timeout=600,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return "error", "", "HERDZ_EXEC timed out"
    result = (completed.stdout or "")[:32000]
    log = (completed.stderr or "")[:2000]
    return ("done" if completed.returncode == 0 else "error"), result, log


def _maybe_alert(task_id: str) -> None:
    command = os.environ.get("HERDZ_ALERT_CMD") or ""
    if not command:
        return
    env = {key: value for key, value in os.environ.items() if key != "HERDZ_TOKEN"}
    env["HERDZ_TASK_ID"] = task_id
    try:
        subprocess.run(command, shell=True, env=env, timeout=30, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return


def _post(base: str, token: str, path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            raw = response.read().decode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:180]
        if token and token in detail:
            detail = detail.replace(token, "herdz_[redacted]")
        raise RuntimeError(f"HTTP {exc.code} {path}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"could not reach HERDZ at {path}") from exc
    try:
        body = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"HERDZ returned a non-JSON body for {path}") from exc
    if not isinstance(body, dict):
        raise RuntimeError(f"HERDZ returned an unexpected body for {path}")
    return body


def _run_ws(base: str, token: str, name: str, machine: str, capabilities: list[str], once: bool) -> int:
    parsed = urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("HERDZ_URL must be http or https")
    secure = parsed.scheme == "https"
    port = parsed.port or (443 if secure else 80)
    raw = socket.create_connection((parsed.hostname, port), timeout=20)
    sock: socket.socket = ssl.create_default_context().wrap_socket(raw, server_hostname=parsed.hostname) if secure else raw
    key = base64.b64encode(os.urandom(16)).decode()
    host = parsed.netloc
    request = (
        f"GET /captains/ws HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"\r\n"
    )
    sock.sendall(request.encode())
    status_line = _read_headers(sock)
    if "101" not in status_line.split("\r\n", 1)[0]:
        raise RuntimeError("websocket upgrade was refused")
    _send_json(sock, {"type": "hello", "name": name, "machine": machine, "capabilities": capabilities})
    ready = _recv_json(sock)
    if ready.get("type") != "ready":
        raise RuntimeError("captain websocket did not become ready")
    print(f"websocket {ready.get('captain_id')}", flush=True)
    while True:
        message = _recv_json(sock)
        if message.get("type") == "task":
            _maybe_alert(str(message.get("id") or ""))
            status, result, log = _execute(message)
            _send_json(sock, {"type": "status", "id": message.get("id"), "status": status, "result": result, "log": log})
            print(f"task {message.get('id')} {status}", flush=True)
            if once:
                return 0
        elif message.get("type") == "error":
            print(str(message.get("error") or "websocket error"), file=sys.stderr)
            return 1
        if once:
            return 0


def _read_headers(sock: socket.socket) -> str:
    data = b""
    while b"\r\n\r\n" not in data:
        part = sock.recv(1024)
        if not part:
            break
        data += part
        if len(data) > 65536:
            break
    return data.decode("utf-8", "replace")


def _send_json(sock: socket.socket, payload: dict) -> None:
    body = json.dumps(payload).encode()
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(body))
    header = bytearray([0x81])
    size = len(body)
    if size < 126:
        header.append(0x80 | size)
    else:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", size))
    sock.sendall(bytes(header) + mask + masked)


def _recv_json(sock: socket.socket) -> dict:
    opcode, payload = _read_frame(sock)
    if opcode == 9:
        _write_unmasked(sock, 10, payload)
        return _recv_json(sock)
    if opcode != 1:
        return {}
    try:
        loaded = json.loads(payload.decode())
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _read_frame(sock: socket.socket) -> tuple[int, bytes]:
    first, second = _read_exact(sock, 2)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(sock, 8))[0]
    if second & 0x80:
        mask = _read_exact(sock, 4)
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(_read_exact(sock, length)))
    else:
        payload = _read_exact(sock, length) if length else b""
    return opcode, payload


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        part = sock.recv(size - len(chunks))
        if not part:
            raise ConnectionError("socket closed")
        chunks.extend(part)
    return bytes(chunks)


def _write_unmasked(sock: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | opcode, len(payload)])
    sock.sendall(bytes(header) + payload)


if __name__ == "__main__":
    sys.exit(main())
