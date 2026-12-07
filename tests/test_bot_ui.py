"""Hermes Swarm Bot agents, model switch, and loopback UI."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermes_swarm.bot_agents import (
    FLASH_MODEL,
    PRO_MODEL,
    Agent,
    AgentError,
    gateway_override,
    parse_model_command,
    parse_novoagente,
    polygon_svg,
    profile_files,
    topic_routes,
)
from hermes_swarm.connections import Catalog
from hermes_swarm.bot_ui import (
    AgentDirectory,
    BotUIError,
    chat_request,
    check_login,
    make_server,
    public_error,
)
from hermes_swarm.paths import repo_root


def test_novoagente_and_model_commands():
    name, description = parse_novoagente("/novoagente Field Notes — keep a source ledger")
    assert name == "Field Notes"
    assert description == "keep a source ledger"
    with pytest.raises(AgentError):
        parse_novoagente("/novoagente onlyname")
    assert parse_model_command("/v4") == PRO_MODEL
    assert parse_model_command("/flash please") == FLASH_MODEL
    assert parse_model_command("hello") is None
    assert gateway_override(FLASH_MODEL) is None
    assert gateway_override(PRO_MODEL) == {"model": PRO_MODEL, "provider": "deepseek"}


def test_create_archive_and_routes(tmp_path: Path):
    installed: list[str] = []
    closed: list[str] = []
    routes: list[dict] = []

    def install(agent: Agent, files: dict[str, str]) -> None:
        installed.append(agent.id)
        assert "provider: deepseek" in files["config.yaml"]
        assert "default: deepseek-flash" in files["config.yaml"]
        assert "deepseek-v4-pro" not in files["config.yaml"]
        assert FLASH_MODEL in files["SOUL.md"]

    directory = AgentDirectory(
        tmp_path / "agents.json",
        tmp_path / "sessions.json",
        chat_id="-100200",
        user_ids=("42",),
        install_profile=install,
        ensure_topic=lambda agent: "15",
        close_topic=lambda agent: closed.append(agent.topic_id),
        rewrite_routes=routes.append,
    )
    created = directory.create(
        {"name": "Field Notes", "description": "ledger", "instructions": "Cite sources.", "tools": ["web", "memory"]}
    )
    assert created.model == FLASH_MODEL
    assert created.topic_id == "15"
    assert installed == ["field-notes"]
    with pytest.raises(AgentError):
        directory.create({"name": "Field Notes", "description": "again", "instructions": "x"})
    reply = directory.command("/v4", "panel:field-notes", True)
    assert PRO_MODEL in reply
    assert directory.active_model("panel:field-notes") == PRO_MODEL
    assert directory.active_model("panel:general") == FLASH_MODEL
    directory.command("/flash", "panel:field-notes", True)
    assert directory.active_model("panel:field-notes") == FLASH_MODEL
    with pytest.raises(AgentError):
        directory.command("/novoagente Secret Desk — notes", "telegram", False)
    archived = directory.archive("field-notes")
    assert archived.archived is True
    assert closed == ["15"]
    assert (tmp_path / "agents.json").is_file()
    assert all(route["profile"] != "field-notes" for route in routes[-1])
    assert any(route["profile"] == "general" for route in routes[-1])
    with pytest.raises(AgentError):
        directory.archive("general")


def test_avatars_are_unique_and_palette_bound():
    first = polygon_svg("general")
    second = polygon_svg("media")
    assert first != second
    assert first.startswith("<svg")
    assert "#E0B44C" in first or "#1ECAD3" in first
    css = (repo_root() / "web" / "swarm-bot" / "app.css").read_text(encoding="utf-8")
    assert "#e0b44c" in css
    assert "#b8873a" in css
    assert "drop-shadow" in css
    assert "[hidden] { display: none !important; }" in css
    assert ".model-v4.is-active" in css


def test_profile_files_do_not_pin_the_pricey_model():
    agent = Agent(id="general", name="General", description="daily", instructions="Be brief.", avatar_seed="general")
    files = profile_files(agent)
    assert "deepseek-v4-pro" not in files["config.yaml"]
    assert "provider: deepseek" in files["config.yaml"]
    assert "default: deepseek-flash" in files["config.yaml"]


def test_chat_request_keeps_the_key_out_of_the_body():
    phrase = "gateway-phrase-not-for-logs"
    request = chat_request("http://127.0.0.1:8642", phrase, "developer", "sess", "hello", FLASH_MODEL)
    assert request.get_header("Authorization") == f"Bearer {phrase}"
    flash_body = json.loads(request.data.decode())
    assert flash_body["model"] == FLASH_MODEL
    assert phrase not in request.data.decode()
    priced = chat_request("http://127.0.0.1:8642", phrase, "developer", "sess", "hello", PRO_MODEL)
    body = json.loads(priced.data.decode())
    assert body["model"] == PRO_MODEL
    assert phrase not in priced.data.decode()
    assert public_error(f"failed {phrase}", phrase) == "gateway request failed"


def test_ui_login_model_toggle_and_loopback(tmp_path: Path):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(path: str, payload: dict | None = None, cookie: str = "", method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read().decode(), response.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(), ""

    status, _body, _cookie = call("/api/agents")
    assert status == 401
    status, body, cookie = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
    assert status == 200
    assert "ui-pass" not in body
    token = cookie.split(";", 1)[0]
    status, body, _cookie = call("/api/agents", cookie=token)
    assert status == 200
    agents = json.loads(body)["agents"]
    assert any(agent["id"] == "developer" for agent in agents)
    status, body, _cookie = call("/api/model", {"session": "panel:developer", "model": PRO_MODEL}, token, "POST")
    assert status == 200
    assert PRO_MODEL in body
    status, page, _cookie = call("/")
    assert status == 200
    assert "Hermes Swarm Bot" in page
    assert "Conexões" in page
    with pytest.raises(BotUIError):
        make_server("0.0.0.0", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "")
    assert check_login("diogo", "ui-pass", "ui-pass")
    assert not check_login("diogo", "nope", "ui-pass")
    server.shutdown()


def test_connections_api_refuses_a_secret_value(tmp_path: Path):
    from hermes_swarm.connections import Catalog

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    catalog = Catalog(tmp_path / "connections.json", present=lambda name: False)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", catalog)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]

    def post(path: str, payload: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Cookie": cookie, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    status, body = post("/api/connections", {"preset": "filesystem"})
    assert status == 201
    assert body["connection"]["status"] == "disabled"
    status, body = post("/api/connections/filesystem/enable", {})
    assert status == 200
    assert body["connection"]["status"] == "saved"
    status, body = post("/api/connections", {"kind": "rest", "title": "Hooks", "url": "https://hooks.example/v1", "token": "not-a-real-token-value"})
    assert status == 400
    stored = (tmp_path / "connections.json").read_text(encoding="utf-8")
    assert "not-a-real-token-value" not in stored
    server.shutdown()


def test_panel_chat_returns_the_model_reply(tmp_path: Path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            if self.path.endswith("/v1/chat/completions"):
                payload = b'{"choices":[{"message":{"role":"assistant","content":"pong from the model"}}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                payload = b'{"object":"hermes.session"}'
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    phrase = "panel-gateway-key"
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        f"http://127.0.0.1:{gateway.server_address[1]}",
        phrase,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    chat = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps({"agent": "general", "message": "Reply with pong.", "session": "panel:general"}).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(chat, timeout=5) as response:
        body = json.loads(response.read().decode())
    assert body["reply"] == "pong from the model"
    assert phrase not in json.dumps(body)
    server.shutdown()
    gateway.shutdown()


def test_telegram_panel_login_hides_the_session(tmp_path: Path):
    phrase = "session-value-not-shown"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    catalog = Catalog(tmp_path / "connections.json")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        catalog,
        telegram_session_path=tmp_path / "telegram-user.session",
        login_writer=lambda code: phrase if code == "12345" else "",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]

    def post(payload: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/telegram-user/login",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Cookie": cookie, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    status, body = post({"session": phrase})
    assert status == 400
    assert phrase not in body
    status, body = post({"code": "12345"})
    assert status == 200
    assert phrase not in body
    assert json.loads(body) == {"ok": True}
    assert (tmp_path / "telegram-user.session").read_text(encoding="utf-8").strip() == phrase
    server.shutdown()


def test_topic_route_shape():
    routes = topic_routes("-100200", {"general": Agent("general", "General", "d", "i", avatar_seed="general", topic_id="1")}, ("7",))
    assert routes[0]["thread_id"] == "1"
    assert routes[1]["chat_id"] == "7"
