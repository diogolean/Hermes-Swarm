"""Captain sandbox lanes, preview paths, panel routes, and plugin tools."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.captain import (
    CaptainError,
    captain_status,
    check_name,
    create_lane,
    read_lane,
    resolve_preview_file,
    send_input,
    stop_lane,
)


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
            return Done("true\n" if state.online else "false\n", returncode=0 if state.online else 1)
        if "tmux" in argv and "ls" in argv:
            return Done("".join(f"lane-{name}\n" for name in state.sessions))
        if "tmux" in argv and "new-session" in argv:
            state.sessions.add(argv[argv.index("-s") + 1][5:])
            return Done()
        if "tmux" in argv and "capture-pane" in argv:
            return Done("ready\n\x1b[31mred\x1b[0m\n")
        if "tmux" in argv and "kill-session" in argv:
            session = argv[argv.index("-t") + 1]
            state.sessions.discard(session[5:])
            return Done()
        if argv[-2:] == ["mkdir", "-p"] or "mkdir" in argv:
            return Done()
        return Done(input or "")

    return run


class State(list):
    def __init__(self):
        super().__init__()
        self.online = True
        self.sessions = set()


def test_lane_names_reject_injection():
    assert check_name("build-1") == "build-1"
    for bad in ("", "../etc", "Lane", "a b", "x" * 42, "lane;rm"):
        with pytest.raises(CaptainError):
            check_name(bad)


def test_preview_blocks_path_traversal(tmp_path):
    project = tmp_path / "site"
    project.mkdir()
    (project / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    assert resolve_preview_file(tmp_path, "site", "") == (project / "index.html").resolve()
    with pytest.raises(CaptainError):
        resolve_preview_file(tmp_path, "site", "../secret.txt")
    with pytest.raises(CaptainError):
        resolve_preview_file(tmp_path, "../site", "index.html")


def test_lane_lifecycle_stays_inside_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path))
    monkeypatch.setenv("HERDZ_CAPTAIN_CONTAINER", "herdz-captain-sandbox")
    state = State()
    runner = _runner(state)
    row = create_lane("demo", "demo", "Build a page", "developer", runner=runner)
    assert row["name"] == "demo"
    assert row["status"] == "running"
    assert (tmp_path / "demo" / ".captain-status.json").is_file()
    assert any(cmd[:4] == ["docker", "exec", "-u", "builder"] for cmd in state)
    assert all(cmd[0] == "docker" for cmd in state)
    output = read_lane("demo", runner=runner)
    assert "ready" in output["output"]
    assert "\x1b" not in output["output"]
    send_input("demo", "ls", runner=runner)
    stop_lane("demo", runner=runner)
    saved = json.loads((tmp_path / "demo" / ".captain-status.json").read_text(encoding="utf-8"))
    assert saved["status"] == "stopped"
    state.online = False
    status = captain_status(runner=runner)
    assert status["container_running"] is False
    assert status["lanes"] == []
    with pytest.raises(CaptainError, match="offline"):
        create_lane("other", runner=runner)


def test_panel_captain_endpoints_and_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    (tmp_path / "workspaces" / "site").mkdir(parents=True)
    (tmp_path / "workspaces" / "site" / "index.html").write_text("<p>app</p>", encoding="utf-8")
    state = State()
    monkeypatch.setattr("hermes_swarm.captain.subprocess.run", _runner(state))
    home = tmp_path / "home"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(path, payload=None, cookie="", method="GET", token=""):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                body = response.read()
                return response.status, body, response.headers.get("Content-Type") or ""
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), ""

    try:
        status, _body, _mime = call("/api/captain/lanes")
        assert status == 401
        status, body, _cookie_header = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
        assert status == 200
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        status, body, _mime = call("/api/captain/lanes", cookie=cookie)
        assert status == 200
        assert json.loads(body)["container_running"] is True
        status, body, _mime = call("/api/captain/lanes", {"name": "demo", "project": "demo", "prompt": "Ship it"}, cookie, "POST")
        assert status == 200
        assert json.loads(body)["name"] == "demo"
        status, body, _mime = call("/api/captain/lanes/demo/output?lines=40", cookie=cookie)
        assert status == 200
        assert "ready" in json.loads(body)["output"]
        status, body, _mime = call("/api/captain/lanes/demo/input", {"text": "pwd"}, cookie, "POST")
        assert status == 200
        status, body, mime = call("/api/captain/preview/site", cookie=cookie)
        assert status == 200
        assert b"<p>app</p>" in body
        assert "text/html" in mime
        status, body, _mime = call("/api/captain/preview/site/../agents.json", cookie=cookie)
        assert status == 400
        status, body, _mime = call("/api/captain/lanes/demo", cookie=cookie, method="DELETE")
        assert status == 200
        bearer = "captain-" + "bearer-ok"
        monkeypatch.setenv("HERDZ_ASK_TOKEN", bearer)
        status, body, _mime = call("/api/captain/lanes", token=bearer)
        assert status == 200
    finally:
        server.shutdown()


def test_plugin_registers_captain_tools():
    source = (Path(__file__).resolve().parents[1] / "plugins" / "swarm-bot" / "__init__.py").read_text(encoding="utf-8")
    for name in ("captain_list_lanes", "captain_start_task", "captain_read_lane", "captain_send_input", "captain_stop_lane"):
        assert name in source
    assert "HERDZ_PANEL_URL" in source
    assert "/api/captain/lanes" in source
    page = Path(__file__).resolve().parents[1] / "web" / "swarm-bot"
    assert 'data-info="terminal"' in (page / "index.html").read_text(encoding="utf-8")
    assert 'const CACHE = "swarm-bot-63"' in (page / "sw.js").read_text(encoding="utf-8")
