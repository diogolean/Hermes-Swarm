"""Captain cockpit WebSocket PTY, skills discovery, and memories listing."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.captain_cockpit import list_memories, list_skills
from hermes_swarm.captain_pty import (
    PtyChild,
    PtyError,
    accept_value,
    clamp_dim,
    close_pty,
    get_winsize,
    pulse_winsize,
    sanitize_session,
    set_winsize,
    spawn_argv,
    spawn_pty,
    _reap_container_attach,
)

ROOT = Path(__file__).resolve().parents[1]


class Done:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _runner(state):
    def run(argv, input=None, capture_output=True, text=True, timeout=20, check=False):
        del capture_output, text, timeout, check
        state.append(list(argv))
        if argv[:2] == ["docker", "inspect"]:
            return Done("true\n", returncode=0)
        if "tmux" in argv and "ls" in argv:
            return Done("captain-main\n")
        if "tmux" in argv and "new-session" in argv:
            return Done()
        if "tmux" in argv and "capture-pane" in argv:
            return Done("ready\n")
        return Done(input or "")

    return run


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def _http(port: int, path: str, cookie: str = "", method: str = "GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


class WsClient:
    def __init__(self, port: int, path: str, cookie: str):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Cookie: {cookie}\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode())
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            header += chunk
        self.header = header.decode("latin1", "replace")
        self.accept = ""
        for line in self.header.split("\r\n"):
            if line.lower().startswith("sec-websocket-accept:"):
                self.accept = line.split(":", 1)[1].strip()
        self.expected = accept_value(key)
        leftover = header.split(b"\r\n\r\n", 1)
        self.buf = bytearray(leftover[1] if len(leftover) == 2 else b"")
        self.sock.settimeout(5)

    def send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", size))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", size))
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def send_json(self, payload: dict) -> None:
        self.send(1, json.dumps(payload).encode())

    def send_text(self, text: str) -> None:
        self.send(1, text.encode())

    def _read_exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            self.buf.extend(chunk)
        data = bytes(self.buf[:size])
        del self.buf[:size]
        return data

    def recv(self) -> tuple[int, bytes]:
        first, second = self._read_exact(2)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        payload = self._read_exact(length) if length else b""
        return opcode, payload

    def recv_until(self, predicate, timeout: float = 4.0):
        deadline = time.time() + timeout
        collected = []
        while time.time() < deadline:
            self.sock.settimeout(max(0.1, deadline - time.time()))
            try:
                opcode, payload = self.recv()
            except (TimeoutError, socket.timeout):
                continue
            collected.append((opcode, payload))
            if predicate(opcode, payload, collected):
                return collected
        raise AssertionError(f"timeout waiting for websocket data: {collected!r}")

    def close(self) -> None:
        try:
            self.send(8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _start_server(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_LOCAL", "1")
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", "/bin/sh")
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(tmp_path / "captain-home"))
    monkeypatch.setattr("hermes_swarm.captain.subprocess.run", _runner([]))
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, home


def test_sanitize_session_and_default():
    assert sanitize_session("") == "captain-main"
    assert sanitize_session("captain-main") == "captain-main"
    assert sanitize_session("lane-demo_1") == "lane-demo_1"
    for bad in ("../etc", "lane demo", "a/b", "sess;id", "captain-first-mate", "agent-captain-first-mate"):
        try:
            sanitize_session(bad)
        except PtyError:
            continue
        raise AssertionError(f"expected rejection for {bad}")


def test_accept_value_matches_rfc_example():
    assert accept_value("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_local_pty_resize_roundtrip(monkeypatch):
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_LOCAL", "1")
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", "/bin/cat")
    proc, master = spawn_pty("captain-main", 90, 30)
    try:
        set_winsize(master, 40, 100)
        rows, cols = get_winsize(master)
        assert (rows, cols) == (40, 100)
        os.write(master, b"hello-pty\n")
        deadline = time.time() + 2
        echoed = b""
        while time.time() < deadline and b"hello-pty" not in echoed:
            try:
                echoed += os.read(master, 1024)
            except BlockingIOError:
                time.sleep(0.02)
        assert b"hello-pty" in echoed
    finally:
        close_pty(proc, master)
    assert proc.poll() is not None


def test_skills_and_memories_discover_temp_files(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    skill = captain_home / ".agents" / "skills" / "lane-watch"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Lane watch\nWatch lanes.\n", encoding="utf-8")
    omp_skill = captain_home / ".omp" / "skills" / "omp-scan"
    omp_skill.mkdir(parents=True)
    (omp_skill / "SKILL.md").write_text("# Omp scan\n", encoding="utf-8")
    extra = tmp_path / "extra-skills" / "from-env"
    extra.mkdir(parents=True)
    (extra / "SKILL.md").write_text("# From env\n", encoding="utf-8")
    (captain_home / "CAPTAIN.md").write_text("Captain notes\n", encoding="utf-8")
    (captain_home / ".omp").mkdir(parents=True, exist_ok=True)
    (captain_home / ".omp" / "notes.md").write_text("omp notes\n", encoding="utf-8")
    work = tmp_path / "workspaces" / "demo"
    work.mkdir(parents=True)
    (work / "README.md").write_text("Demo workspace\n", encoding="utf-8")
    (work / "PLAN.md").write_text("Plan\n", encoding="utf-8")
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    monkeypatch.setenv("HERDZ_CAPTAIN_SKILLS_DIR", str(tmp_path / "extra-skills"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    skills = list_skills(home)
    ids = {row["id"] for row in skills["skills"]}
    assert {"lane-watch", "omp-scan", "from-env"} <= ids


def test_skills_scan_all_existing_roots_including_deploy(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    empty = captain_home / ".agents" / "skills"
    empty.mkdir(parents=True)
    omp = captain_home / ".omp" / "skills" / "omp-scan"
    omp.mkdir(parents=True)
    (omp / "SKILL.md").write_text("# Omp scan\n", encoding="utf-8")
    nested = captain_home / "skills" / "home-skill"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_text("# Home skill\n", encoding="utf-8")
    deploy = tmp_path / "deploy-root" / "skills" / "deploy-skill"
    deploy.mkdir(parents=True)
    (deploy / "SKILL.md").write_text("# Deploy skill\n", encoding="utf-8")
    extra = tmp_path / "extra-skills" / "from-env"
    extra.mkdir(parents=True)
    (extra / "SKILL.md").write_text("# From env\n", encoding="utf-8")
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    monkeypatch.setenv("HERDZ_CAPTAIN_SKILLS_DIR", str(tmp_path / "extra-skills"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "missing-workspaces"))
    monkeypatch.setattr("hermes_swarm.captain_cockpit.DEFAULT_DEPLOY_SKILLS", tmp_path / "deploy-root" / "skills")
    payload = list_skills(home)
    ids = {row["id"] for row in payload["skills"]}
    assert {"omp-scan", "home-skill", "deploy-skill", "from-env"} <= ids
    assert payload["count"] >= 4


def test_pty_websocket_auth_handshake_echo_resize_ping(tmp_path: Path, monkeypatch):
    server, _home = _start_server(tmp_path, monkeypatch)
    port = server.server_address[1]
    try:
        code, body, _headers = _http(port, "/api/captain/ws/pty?session=captain-main")
        assert code == 401
        cookie = _login(port)
        code, body, _headers = _http(port, "/api/captain/ws/pty?session=captain-main", cookie)
        assert code == 426
        code, body, _headers = _http(port, "/api/captain/ws/pty?session=../etc", cookie)
        assert code == 400
        client = WsClient(port, "/api/captain/ws/pty?session=captain-main&cols=80&rows=24", cookie)
        assert "101" in client.header.split("\r\n", 1)[0]
        assert client.accept == client.expected
        frames = client.recv_until(lambda opcode, payload, _all: opcode == 1 and b"ready" in payload)
        ready = json.loads(frames[-1][1].decode())
        assert ready["type"] == "ready"
        assert ready["session"] == "captain-main"
        client.send_json({"type": "ping", "t": 123456})
        pong_frames = client.recv_until(lambda opcode, payload, _all: opcode == 1 and b"pong" in payload)
        pong = json.loads([payload for opcode, payload in pong_frames if opcode == 1 and b"pong" in payload][-1].decode())
        assert pong == {"type": "pong", "t": 123456}
        client.send_json({"type": "resize", "cols": 100, "rows": 32})
        resize_frames = client.recv_until(lambda opcode, payload, _all: opcode == 1 and b"resize" in payload)
        resized = json.loads([payload for opcode, payload in resize_frames if opcode == 1 and b'"resize"' in payload][-1].decode())
        assert resized["cols"] == 100
        assert resized["rows"] == 32
        client.send_text("echo HERDZ_PTY_OK\n")
        echoed = client.recv_until(
            lambda opcode, payload, collected: b"HERDZ_PTY_OK" in b"".join(item[1] for item in collected),
            timeout=5,
        )
        blob = b"".join(item[1] for item in echoed)
        assert b"HERDZ_PTY_OK" in blob
        client.close()
        time.sleep(0.2)
        again = WsClient(port, "/api/captain/ws/pty?session=captain-main&cols=80&rows=24", cookie)
        again.recv_until(lambda opcode, payload, _all: opcode == 1 and b"ready" in payload)
        again.close()
    finally:
        server.shutdown()


def test_skills_memories_and_vendor_assets_http(tmp_path: Path, monkeypatch):
    captain_home = tmp_path / "captain-home"
    skill = captain_home / "skills" / "cockpit-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Cockpit skill\n", encoding="utf-8")
    (captain_home / "CAPTAIN.md").write_text("hello captain\n", encoding="utf-8")
    server, _home = _start_server(tmp_path, monkeypatch)
    port = server.server_address[1]
    try:
        cookie = _login(port)
        code, body, _headers = _http(port, "/api/captain/skills", cookie)
        assert code == 200
        payload = json.loads(body.decode())
        assert any(row["id"] == "cockpit-skill" for row in payload["skills"])
        code, body, _headers = _http(port, "/api/captain/memories", cookie)
        assert code == 200
        memories = json.loads(body.decode())
        assert any(row["title"] == "CAPTAIN.md" for row in memories["memories"])
        code, body, _headers = _http(port, "/api/captain/memories?id=CAPTAIN.md", cookie)
        assert code == 200
        detail = json.loads(body.decode())
        assert "hello captain" in detail["content"]
        code, body, headers = _http(port, "/vendor/xterm/xterm.js")
        assert code == 200
        assert b"Terminal" in body
        code, body, _headers = _http(port, "/vendor/xterm/addon-fit.js")
        assert code == 200
        code, body, _headers = _http(port, "/vendor/xterm/xterm.css")
        assert code == 200
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
        assert "/vendor/xterm/xterm.js" in page
        script = (ROOT / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
        assert "/api/captain/ws/pty" in script
        assert "CLOUD GPU ON" in script
    finally:
        server.shutdown()


def _pids_with_marker(marker: str) -> list[int]:
    found: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return found
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if marker in cmd:
            found.append(int(entry.name))
    return found


def test_close_pty_reaps_local_child_without_orphans(monkeypatch, tmp_path: Path):
    marker = f"herdz-pty-reap-{os.getpid()}"
    script = tmp_path / f"{marker}.sh"
    script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_LOCAL", "1")
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", str(script))
    proc, master = spawn_pty("captain-main", 80, 24)
    time.sleep(0.1)
    assert proc.poll() is None
    assert _pids_with_marker(marker)
    close_pty(proc, master)
    deadline = time.time() + 2
    while time.time() < deadline and (proc.poll() is None or _pids_with_marker(marker)):
        time.sleep(0.05)
    assert proc.poll() is not None
    assert _pids_with_marker(marker) == []


def test_websocket_close_reaps_pty_child(tmp_path: Path, monkeypatch):
    marker = f"herdz-pty-ws-{os.getpid()}"
    script = tmp_path / f"{marker}.sh"
    script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    server, _home = _start_server(tmp_path, monkeypatch)
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", str(script))
    port = server.server_address[1]
    try:
        cookie = _login(port)
        client = WsClient(port, "/api/captain/ws/pty?session=captain-main&cols=80&rows=24", cookie)
        client.recv_until(lambda opcode, payload, _all: opcode == 1 and b"ready" in payload)
        deadline = time.time() + 2
        while time.time() < deadline and not _pids_with_marker(marker):
            time.sleep(0.05)
        assert _pids_with_marker(marker)
        client.close()
        deadline = time.time() + 3
        while time.time() < deadline and _pids_with_marker(marker):
            time.sleep(0.05)
        assert _pids_with_marker(marker) == []
    finally:
        server.shutdown()


def test_container_attach_cleanup_never_kills_tmux_session(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=5, check=False):
        del capture_output, text, timeout, check
        calls.append(list(argv))
        return Done()

    monkeypatch.delenv("HERDZ_CAPTAIN_PTY_LOCAL", raising=False)
    monkeypatch.setattr("hermes_swarm.captain_pty.subprocess.run", fake_run)
    monkeypatch.setattr("hermes_swarm.captain.container_name", lambda: "herdz-captain-sandbox")
    proc = PtyChild(1234, session="captain-main", client_tag="abc123def")
    argv = spawn_argv("captain-main", "abc123def")
    joined_argv = " ".join(argv)
    assert "tmux" in joined_argv
    assert "attach-session" in joined_argv
    assert "kill-session" not in joined_argv
    _reap_container_attach(proc)
    assert calls
    joined = " ".join(calls[0])
    assert "kill-session" not in joined
    assert "herdz-pty-abc123def" in joined or "abc123def" in joined
    assert "docker" in calls[0]


def test_clamp_dim_bounds():
    assert clamp_dim("12", 80, 2, 500) == 12
    assert clamp_dim("nope", 80, 2, 500) == 80
    assert clamp_dim(1, 80, 2, 500) == 2
    assert clamp_dim(900, 80, 2, 500) == 500


def test_pulse_winsize_restores_requested_size(monkeypatch):
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_LOCAL", "1")
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", "/bin/cat")
    proc, master = spawn_pty("captain-main", 90, 30)
    try:
        pulse_winsize(master, 28, 100)
        rows, cols = get_winsize(master)
        assert (rows, cols) == (28, 100)
    finally:
        close_pty(proc, master)


def test_idle_tui_redraws_after_pty_attach(tmp_path: Path, monkeypatch):
    script = tmp_path / "idle_tui.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import signal, sys, time\n"
        "def redraw(*_args):\n"
        "    sys.stdout.write('OMP_TUI_REDRAW\\n')\n"
        "    sys.stdout.flush()\n"
        "signal.signal(signal.SIGWINCH, redraw)\n"
        "while True:\n"
        "    time.sleep(0.2)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    server, _home = _start_server(tmp_path, monkeypatch)
    monkeypatch.setenv("HERDZ_CAPTAIN_PTY_SHELL", str(script))
    port = server.server_address[1]
    try:
        cookie = _login(port)
        client = WsClient(port, "/api/captain/ws/pty?session=captain-main&cols=80&rows=24", cookie)
        frames = client.recv_until(
            lambda opcode, payload, collected: b"OMP_TUI_REDRAW" in b"".join(item[1] for item in collected),
            timeout=5,
        )
        blob = b"".join(item[1] for item in frames)
        assert b"OMP_TUI_REDRAW" in blob
        client.send_json({"type": "redraw"})
        redraw_frames = client.recv_until(
            lambda opcode, payload, collected: opcode == 1 and b'"redraw"' in payload,
            timeout=4,
        )
        assert any(opcode == 1 and b'"redraw"' in payload for opcode, payload in redraw_frames)
        client.close()
    finally:
        server.shutdown()


def test_cockpit_client_fits_and_requests_redraw():
    script = (ROOT / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
    assert "function scheduleCockpitFit(" in script
    assert "function cockpitHostReady(" in script
    assert 'type: "redraw"' in script
    assert "/api/captain/main" in script
    html = (ROOT / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")
    assert 'id="captain-topbar"' in html
    assert html.count("Captain ·") == 1
