"""RFC 6455 WebSocket PTY for the Captain cockpit terminal.

The live UI binds a browser xterm.js session to a real Linux PTY. Production
attaches `docker exec -it` to a tmux session inside the Captain sandbox.
Tests set `HERDZ_CAPTAIN_PTY_LOCAL=1` so the same handler talks to a local
shell and never needs Docker.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import signal
import socket
import struct
import subprocess
import termios
import time
import uuid
from pathlib import Path
from typing import Any

SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
DEFAULT_SESSION = "captain-main"
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_SKIP = "captain-first-mate"
_MAX_FRAME = 1_000_000
_READ_CHUNK = 65536


class PtyError(ValueError):
    """A public PTY failure. The message has no secret."""


def accept_value(key: str) -> str:
    digest = hashlib.sha1((key.strip() + _GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def local_pty_enabled() -> bool:
    return os.environ.get("HERDZ_CAPTAIN_PTY_LOCAL", "").strip().lower() in {"1", "true", "yes", "on"}


def sanitize_session(value: str | None) -> str:
    text = (value or "").strip() or DEFAULT_SESSION
    if not SESSION_RE.fullmatch(text):
        raise PtyError("session is invalid")
    if text == _SKIP or text.endswith(f"-{_SKIP}") or _SKIP in text.split("."):
        raise PtyError("agent is not available")
    return text


def clamp_dim(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def set_winsize(fd: int, rows: int, cols: int) -> None:
    packed = struct.pack("HHHH", max(1, rows), max(2, cols), 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def pulse_winsize(fd: int, rows: int, cols: int) -> tuple[int, int]:
    """Nudge TIOCSWINSZ so an idle TUI receives SIGWINCH and redraws."""
    rows = max(1, int(rows or 24))
    cols = max(2, int(cols or 80))
    bumped_rows = rows + 1 if rows < 200 else max(1, rows - 1)
    set_winsize(fd, bumped_rows, cols)
    set_winsize(fd, rows, cols)
    return rows, cols


def get_winsize(fd: int) -> tuple[int, int]:
    packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
    rows, cols, _xp, _yp = struct.unpack("HHHH", packed)
    return int(rows), int(cols)


class WsBuffer:
    """Byte buffer that reassembles RFC 6455 frames from a stream socket."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.closed = False

    def feed(self, data: bytes) -> None:
        if data:
            self.buf.extend(data)

    def recv_ready(self) -> bool:
        try:
            chunk = self.sock.recv(_READ_CHUNK)
        except BlockingIOError:
            return True
        except OSError:
            self.closed = True
            return False
        if not chunk:
            self.closed = True
            return False
        self.buf.extend(chunk)
        return True

    def _need(self, size: int) -> bool:
        return len(self.buf) >= size

    def pop_frame(self) -> tuple[int, bytes] | None:
        if len(self.buf) < 2:
            return None
        first = self.buf[0]
        second = self.buf[1]
        opcode = first & 0x0F
        masked = (second & 0x80) != 0
        length = second & 0x7F
        header = 2
        if length == 126:
            if len(self.buf) < 4:
                return None
            length = struct.unpack("!H", self.buf[2:4])[0]
            header = 4
        elif length == 127:
            if len(self.buf) < 10:
                return None
            length = struct.unpack("!Q", self.buf[2:10])[0]
            header = 10
        if length > _MAX_FRAME:
            raise PtyError("websocket frame is too large")
        mask_len = 4 if masked else 0
        total = header + mask_len + length
        if len(self.buf) < total:
            return None
        mask = bytes(self.buf[header : header + mask_len]) if masked else b""
        start = header + mask_len
        payload = bytes(self.buf[start : start + length])
        del self.buf[:total]
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        if not masked:
            raise PtyError("client frames must be masked")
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


def send_json(sock: socket.socket, payload: dict[str, Any]) -> None:
    write_frame(sock, 1, json.dumps(payload, separators=(",", ":")).encode())


def send_bytes(sock: socket.socket, payload: bytes) -> None:
    if payload:
        write_frame(sock, 2, payload)


def _ensure_live_session(session: str) -> None:
    from hermes_swarm import captain

    if not captain.container_running():
        raise PtyError("Sandbox is offline")
    try:
        captain.ensure_session(session)
        return
    except captain.CaptainError:
        pass
    if session == DEFAULT_SESSION:
        captain.ensure_session(DEFAULT_SESSION)


def _docker_tmux(args: list[str], timeout: float = 4.0) -> str:
    from hermes_swarm.captain import container_name

    completed = subprocess.run(
        ["docker", "exec", "-u", "builder", container_name(), "tmux", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout or ""


def refresh_tmux_clients(session: str) -> None:
    """Ask every tmux client on this session to repaint. Never kill the session."""
    if local_pty_enabled():
        return
    name = sanitize_session(session)
    try:
        listing = _docker_tmux(["list-clients", "-t", name, "-F", "#{client_tty}"])
    except (OSError, subprocess.TimeoutExpired, Exception):
        return
    for tty in listing.splitlines():
        client = tty.strip()
        if not client:
            continue
        try:
            _docker_tmux(["refresh-client", "-t", client])
        except (OSError, subprocess.TimeoutExpired, Exception):
            continue


def capture_pane_ansi(session: str) -> bytes:
    """Return the live pane with escape sequences so xterm can paint immediately."""
    if local_pty_enabled():
        return b""
    name = sanitize_session(session)
    try:
        text = _docker_tmux(["capture-pane", "-e", "-p", "-J", "-t", name])
    except (OSError, subprocess.TimeoutExpired, Exception):
        return b""
    if not text:
        return b""
    body = text.replace("\n", "\r\n")
    return f"\x1b[H\x1b[2J{body}".encode("utf-8", "replace")


def spawn_argv(session: str, client_tag: str = "") -> list[str]:
    if local_pty_enabled():
        raw = (os.environ.get("HERDZ_CAPTAIN_PTY_SHELL") or "").strip()
        if raw:
            return raw.split()
        if Path("/bin/bash").is_file():
            return ["/bin/bash"]
        return ["/bin/sh"]
    from hermes_swarm.captain import container_name

    tag = client_tag or "untagged"
    return [
        "docker",
        "exec",
        "-it",
        "-u",
        "builder",
        "-e",
        "TERM=xterm-256color",
        "-e",
        f"HERDZ_PTY_CLIENT={tag}",
        container_name(),
        "sh",
        "-c",
        'pidfile="/tmp/herdz-pty-${HERDZ_PTY_CLIENT}.pid"; echo $$ > "$pidfile"; exec tmux attach-session -t "$1"',
        "herdz-pty",
        session,
    ]


class PtyChild:
    """Tiny Popen stand-in for a process started with os.login_tty."""

    def __init__(self, pid: int, *, session: str = "", client_tag: str = "") -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.session = session
        self.client_tag = client_tag

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        try:
            waited, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.returncode = 0
            return self.returncode
        if waited == 0:
            return None
        self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.time() + timeout
        while True:
            code = self.poll()
            if code is not None:
                return code
            if deadline is not None and time.time() >= deadline:
                raise TimeoutError("pty child still running")
            time.sleep(0.02)

    def terminate(self) -> None:
        try:
            os.kill(self.pid, signal.SIGTERM)
        except OSError:
            pass

    def kill(self) -> None:
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass


def spawn_pty(session: str, cols: int, rows: int) -> tuple[PtyChild, int]:
    name = sanitize_session(session)
    if not local_pty_enabled():
        _ensure_live_session(name)
    client_tag = uuid.uuid4().hex
    argv = spawn_argv(name, client_tag)
    master, slave = pty.openpty()
    try:
        set_winsize(master, rows, cols)
        pid = os.fork()
    except Exception:
        os.close(master)
        os.close(slave)
        raise
    if pid == 0:
        try:
            os.close(master)
            os.login_tty(slave)
            os.environ["TERM"] = "xterm-256color"
            os.environ["COLORTERM"] = "truecolor"
            os.execvp(argv[0], argv)
        except Exception:
            os._exit(127)
    os.close(slave)
    flags = fcntl.fcntl(master, fcntl.F_GETFL)
    fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    return PtyChild(pid, session=name, client_tag=client_tag), master


def _reap_container_attach(proc: PtyChild | subprocess.Popen[bytes] | None) -> None:
    """Detach and stop the tagged container tmux client. Never kill the session."""
    if proc is None or local_pty_enabled():
        return
    tag = str(getattr(proc, "client_tag", "") or "")
    if not tag or not re.fullmatch(r"[A-Za-z0-9]+", tag):
        return
    try:
        from hermes_swarm.captain import container_name

        container = container_name()
    except Exception:
        return
    script = (
        'pidfile="/tmp/herdz-pty-$1.pid"; '
        'if [ -f "$pidfile" ]; then '
        'pid=$(cat "$pidfile" 2>/dev/null || true); '
        'if [ -n "$pid" ]; then '
        'kill -HUP "$pid" 2>/dev/null || true; '
        'kill -TERM "$pid" 2>/dev/null || true; '
        "fi; "
        'rm -f "$pidfile"; '
        "fi"
    )
    try:
        subprocess.run(
            ["docker", "exec", "-u", "builder", container, "sh", "-c", script, "herdz-pty", tag],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def close_pty(proc: PtyChild | subprocess.Popen[bytes] | None, master: int | None) -> None:
    if master is not None and not local_pty_enabled():
        try:
            os.write(master, b"\x02d")
        except OSError:
            pass
        time.sleep(0.05)
    if master is not None:
        try:
            os.close(master)
        except OSError:
            pass
    if proc is None:
        _reap_container_attach(proc)
        return
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGHUP)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        deadline = time.time() + 1.0
        while proc.poll() is None and time.time() < deadline:
            time.sleep(0.02)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            deadline = time.time() + 0.4
            while proc.poll() is None and time.time() < deadline:
                time.sleep(0.02)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
    else:
        try:
            proc.wait(timeout=0.2)
        except Exception:
            pass
    _reap_container_attach(proc)


def _handle_control(sock: socket.socket, master: int, payload: bytes, state: dict[str, Any]) -> bool:
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(message, dict):
        return False
    kind = str(message.get("type") or "")
    if kind == "resize":
        cols = clamp_dim(message.get("cols"), 80, 2, 500)
        rows = clamp_dim(message.get("rows"), 24, 1, 200)
        set_winsize(master, rows, cols)
        state["cols"] = cols
        state["rows"] = rows
        send_json(sock, {"type": "resize", "cols": cols, "rows": rows})
        return True
    if kind == "redraw":
        cols = clamp_dim(state.get("cols"), 80, 2, 500)
        rows = clamp_dim(state.get("rows"), 24, 1, 200)
        pulse_winsize(master, rows, cols)
        refresh_tmux_clients(str(state.get("session") or DEFAULT_SESSION))
        send_json(sock, {"type": "redraw", "cols": cols, "rows": rows})
        return True
    if kind == "ping":
        send_json(sock, {"type": "pong", "t": message.get("t")})
        return True
    return False


def serve_pty(sock: socket.socket, session: str, cols: int, rows: int) -> None:
    """Bridge one authenticated websocket to a PTY until either side closes."""
    proc: PtyChild | None = None
    master: int | None = None
    sock.setblocking(False)
    reader = WsBuffer(sock)
    try:
        proc, master = spawn_pty(session, cols, rows)
        send_json(sock, {"type": "ready", "session": session, "cols": cols, "rows": rows})
        state: dict[str, Any] = {"session": session, "cols": cols, "rows": rows}
        started = time.time()
        pulses = 0
        got_output = False
        bootstrapped = False
        pulse_winsize(master, rows, cols)
        refresh_tmux_clients(session)
        while True:
            watch = [sock, master]
            timeout = 0.08 if pulses < 4 or not got_output else 30.0
            try:
                readable, _, exceptional = select.select(watch, [], watch, timeout)
            except (InterruptedError, ValueError):
                break
            if exceptional:
                break
            now = time.time()
            if pulses < 4 and now - started >= 0.08 * (pulses + 1):
                pulse_winsize(master, int(state["rows"]), int(state["cols"]))
                refresh_tmux_clients(session)
                pulses += 1
            if not got_output and not bootstrapped and now - started >= 0.28:
                snapshot = capture_pane_ansi(session)
                if snapshot:
                    try:
                        send_bytes(sock, snapshot)
                    except OSError:
                        return
                bootstrapped = True
            if sock in readable:
                if not reader.recv_ready():
                    break
                while True:
                    try:
                        frame = reader.pop_frame()
                    except PtyError:
                        return
                    if frame is None:
                        break
                    opcode, payload = frame
                    if opcode == 8:
                        try:
                            write_frame(sock, 8, payload[:125])
                        except OSError:
                            pass
                        return
                    if opcode == 9:
                        write_frame(sock, 10, payload)
                        continue
                    if opcode == 10:
                        continue
                    if opcode in {1, 2} and payload:
                        if opcode == 1 and payload[:1] == b"{" and _handle_control(sock, master, payload, state):
                            continue
                        try:
                            os.write(master, payload)
                        except OSError:
                            return
            if master in readable:
                try:
                    chunk = os.read(master, _READ_CHUNK)
                except BlockingIOError:
                    chunk = b""
                except OSError as exc:
                    if exc.errno in {errno.EIO, errno.EBADF}:
                        break
                    raise
                if not chunk:
                    break
                got_output = True
                try:
                    send_bytes(sock, chunk)
                except OSError:
                    return
            if proc.poll() is not None and master not in readable:
                break
    except Exception:
        try:
            send_json(sock, {"type": "error", "error": "pty failed"})
        except Exception:
            pass
    finally:
        close_pty(proc, master)
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
