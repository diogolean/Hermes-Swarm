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
    discover_agents,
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
    completion_text,
    consume_telegram_commands,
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


def test_rename_renames_the_topic_and_delete_needs_the_name(tmp_path: Path):
    renamed: list[tuple[str, str, str]] = []
    closed: list[str] = []
    written: list[dict[str, str]] = []

    def install(agent: Agent, files: dict[str, str]) -> None:
        written.append(files)

    directory = AgentDirectory(
        tmp_path / "agents.json",
        tmp_path / "sessions.json",
        chat_id="-100200",
        install_profile=install,
        ensure_topic=lambda agent: "15",
        close_topic=lambda agent: closed.append(agent.topic_id),
        rename_topic=lambda agent, previous: renamed.append((previous, agent.name, agent.topic_id)),
        hermes_home=tmp_path / "home",
    )
    (tmp_path / "home" / "profiles").mkdir(parents=True)
    created = directory.create({"name": "Field Notes", "description": "ledger", "instructions": "Cite sources."})
    directory.update(created.id, {"avatar_seed": "field-notes-2"})
    assert "config.yaml" not in written[-1]
    assert "field-notes-2" in written[-1]["distribution.yaml"]
    directory.update(created.id, {"name": "Field Ledger", "description": "ledger", "instructions": "Cite sources."})
    assert renamed == [("Field Notes", "Field Ledger", "15")]
    with pytest.raises(AgentError, match="digite o nome"):
        directory.delete(created.id, "errado")
    directory.delete(created.id, "Field Ledger")
    assert created.id not in directory.agents
    assert closed == ["15"]
    with pytest.raises(AgentError):
        directory.delete("general", "General")


def test_avatars_are_unique_and_palette_bound():
    first = polygon_svg("developer")
    second = polygon_svg("media")
    assert first != second
    assert "avatar-star.webp" in first
    assert "--hue:" in first
    assert polygon_svg("developer") == first
    mark = Agent(id="general", name="Cadu", description="", instructions="").public()["avatar"]
    assert "herdz-logo.webp" in mark
    assert "avatar-star.webp" not in mark
    css = (repo_root() / "web" / "swarm-bot" / "app.css").read_text(encoding="utf-8")
    assert "#e0b44c" in css
    assert "#b8873a" in css
    assert "drop-shadow" in css
    assert "[hidden] { display: none !important; }" in css
    assert ".model-v4.is-active" in css


def test_large_zip_upload_stages_on_panel(tmp_path: Path):
    import io
    import zipfile

    home = tmp_path / "hermes"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "panel-gateway-key",
        hermes_home=home,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
        zipped.writestr("readme.txt", "panel upload check\n")
        zipped.writestr("bulk.bin", b"z" * (12 * 1024 * 1024))
    boundary = "----large"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"session\"\r\n\r\npanel:ui-reverse\r\n".encode()
        + f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"large.zip\"\r\nContent-Type: application/zip\r\n\r\n".encode()
        + archive.getvalue()
        + f"\r\n--{boundary}--\r\n".encode()
    )
    upload = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/attachments",
        data=body,
        method="POST",
        headers={"Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(upload, timeout=120) as response:
        payload = json.loads(response.read().decode())
    assert payload["id"]
    assert any("readme.txt" in item["name"] for item in payload["files"])
    server.shutdown()


def test_upload_limit_error_names_100_mb():
    from hermes_swarm.attachments import PANEL_UPLOAD_LIMIT
    from hermes_swarm.bot_ui import BotHandler, BotUIError

    handler = BotHandler.__new__(BotHandler)
    with pytest.raises(BotUIError, match="100 MB"):
        handler._upload_too_large(PANEL_UPLOAD_LIMIT + 1)


def test_uploaded_png_replaces_the_generated_star(tmp_path: Path):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path / "home")
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 40
    directory.save_avatar("developer", "icon.png", png)
    shown = directory.present(directory.agents["developer"])
    assert "/avatars/developer.png?v=" in shown["avatar"]
    assert "agent-icon" in shown["avatar"]
    directory.clear_avatar("developer")
    assert "avatar-star.webp" in directory.present(directory.agents["developer"])["avatar"]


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
    assert "[redacted]" in public_error(f"failed {phrase}", phrase)
    assert phrase not in public_error(f"failed {phrase}", phrase)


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
    assert "HERDZ" in page
    assert "Hermes Swarm Bot" not in page
    assert "Connections" in page
    assert "DeepSeek V4 Flash" in page
    assert "Gerar BUILD.md" not in page
    assert "Attach file" in page
    assert "Only providers with a saved key" in page
    assert "Toolsets" in page
    assert "Memory" in page
    assert "Cron Jobs" in page
    assert 'data-info="session"' in page
    assert 'data-info="models"' in page
    assert 'data-info="mcp"' in page
    assert 'data-info="skills"' in page
    assert "solte fotos ou zip aqui" not in page
    assert "send-status" in page
    assert "swarm-build" in page
    assert "app.js?v=" in page
    assert "use-flash" not in page
    status, worker, _cookie = call("/sw.js")
    assert status == 200
    assert "skipWaiting" in worker
    assert "clients.claim" in worker
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
        assert "no-cache" in (response.headers.get("Cache-Control") or "")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/sw.js", timeout=5) as response:
        assert "no-cache" in (response.headers.get("Cache-Control") or "")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/version", timeout=5) as response:
        assert "build" in response.read().decode()
        assert "no-cache" in (response.headers.get("Cache-Control") or "")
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


def test_panel_chat_returns_the_model_reply(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("hermes_swarm.model_catalog.read_provider_key", lambda _home, _provider: "")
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
    assert body["reply"].startswith("pong from the model")
    assert "did not return model metadata" in body["reply"]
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


def test_completion_text_reads_reasoning_when_content_is_empty():
    raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": None, "reasoning_content": "pong"}}]})
    assert completion_text(raw) == "pong"
    assert completion_text("{") == ""


def test_panel_list_comes_from_installed_profiles(tmp_path: Path):
    home = tmp_path / "hermes"
    visible = home / "profiles" / "ui-reverse"
    visible.mkdir(parents=True)
    (visible / "SOUL.md").write_text("# ui-reverse\n\nReads screenshots.\n", encoding="utf-8")
    (visible / "distribution.yaml").write_text('description: "Screenshot study"\n', encoding="utf-8")
    hidden = home / "profiles" / "old-bot"
    hidden.mkdir()
    (hidden / "SOUL.md").write_text("# Old Bot\n", encoding="utf-8")
    (hidden / "ARCHIVED").write_text("archived\n", encoding="utf-8")
    notes = home / "profiles" / "field-notes"
    notes.mkdir()
    (notes / "SOUL.md").write_text("# Field Notes\n", encoding="utf-8")
    (home / "telegram-topics.json").write_text(
        json.dumps({"chat_id": "hidden", "topics": {"UI Reverse": "24", "General": "1", "Field Notes": "99"}}),
        encoding="utf-8",
    )
    closed: list[str] = []
    retired: list[str] = []
    directory = AgentDirectory(
        tmp_path / "agents.json",
        tmp_path / "sessions.json",
        hermes_home=home,
        chat_id="-100200",
        ensure_topic=lambda _agent: "99",
        close_topic=lambda agent: closed.append(agent.id),
        retire_profile=lambda agent: retired.append(agent.id),
        rewrite_routes=lambda _routes: None,
    )
    public = directory.list_public()
    ids = [item["id"] for item in public]
    assert ids == ["general", "field-notes", "paid-media-expert", "ui-reverse"]
    assert "developer" not in ids
    ui = next(item for item in public if item["id"] == "ui-reverse")
    assert ui["name"] == "UI Reverse"
    assert ui["topic_id"] == "24"
    assert "chat_id" not in (home / "telegram-topics.json").read_text(encoding="utf-8") or "hidden" in (home / "telegram-topics.json").read_text(encoding="utf-8")
    directory.archive("field-notes")
    assert "Field Notes" not in (home / "telegram-topics.json").read_text(encoding="utf-8")
    assert "hidden" in (home / "telegram-topics.json").read_text(encoding="utf-8")
    assert (notes / "ARCHIVED").is_file()
    assert closed == ["field-notes"]
    assert retired == ["field-notes"]
    assert "field-notes" not in [item["id"] for item in directory.list_public()]
    assert discover_agents(home)["ui-reverse"].name == "UI Reverse"
    assert discover_agents(home)["general"].name == "🧠⚡HERDZ"
    (home / "profiles" / "general").mkdir(parents=True)
    (home / "profiles" / "general" / "SOUL.md").write_text("# Mesa\n\nOrquestra.\n", encoding="utf-8")
    assert discover_agents(home)["general"].name == "Mesa"
    (home / "profiles" / "general" / "SOUL.md").write_text("# Cadu\n\nOrquestra.\n", encoding="utf-8")
    assert discover_agents(home)["general"].name == "🧠⚡HERDZ"


def test_telegram_command_is_not_replayed_then_creates(tmp_path: Path):
    import sqlite3

    home = tmp_path / "hermes"
    (home / "profiles" / "general").mkdir(parents=True)
    (home / "profiles" / "general" / "SOUL.md").write_text("# general\n", encoding="utf-8")
    database = home / "state.db"
    connection = sqlite3.connect(database)
    connection.execute("create table sessions (id text, thread_id text)")
    connection.execute("create table messages (id integer, session_id text, role text, content text)")
    connection.execute("insert into sessions values ('s1', '1')")
    connection.execute("insert into messages values (1, 's1', 'user', '/novoagente Old Name — already there')")
    connection.commit()
    connection.close()

    def install(agent: Agent, files: dict[str, str]) -> None:
        folder = home / "profiles" / agent.id
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")

    directory = AgentDirectory(
        tmp_path / "agents.json",
        tmp_path / "sessions.json",
        hermes_home=home,
        install_profile=install,
        ensure_topic=lambda _agent: "15",
        rewrite_routes=lambda _routes: None,
    )
    assert consume_telegram_commands(directory, home) == 0
    assert "old-name" not in directory.agents
    connection = sqlite3.connect(database)
    connection.execute("insert into messages values (2, 's1', 'user', '/novoagente Field Notes — ledger')")
    connection.execute("insert into messages values (3, 's1', 'user', '/v4')")
    connection.commit()
    connection.close()
    assert consume_telegram_commands(directory, home) == 2
    assert (home / "profiles" / "field-notes" / "SOUL.md").is_file()
    assert directory.active_model("panel:general") == PRO_MODEL or directory.active_model("telegram") == PRO_MODEL


def test_installed_profile_is_owned_like_the_hermes_user(tmp_path: Path):
    from hermes_swarm.bot_host import install_on_host

    home = tmp_path / "hermes"
    (home / "profiles" / "developer").mkdir(parents=True)
    agent = Agent("field-notes", "Field Notes", "ledger", "Cite sources.")

    def runner(_argv, check=False, capture_output=True, text=True):
        del check, capture_output, text

        class Done:
            returncode = 0
            stderr = ""
            stdout = ""

        return Done()

    install_on_host(
        agent,
        {"SOUL.md": "# hi\n", "config.yaml": "model: {}\n", "distribution.yaml": "name: field-notes\n"},
        home=home,
        runner=runner,
    )
    folder = home / "profiles" / "field-notes"
    assert folder.stat().st_mode & 0o777 == 0o755
    assert (folder / "SOUL.md").stat().st_mode & 0o777 == 0o644
    assert (folder / "distribution.yaml").stat().st_mode & 0o777 == 0o644
    assert (folder / "config.yaml").stat().st_mode & 0o777 == 0o640


def test_topic_route_shape():
    routes = topic_routes("-100200", {"general": Agent("general", "General", "d", "i", avatar_seed="general", topic_id="1")}, ("7",))
    assert routes[0]["thread_id"] == "1"
    assert routes[1]["chat_id"] == "7"


def test_staged_zip_is_unpacked_before_the_model_replies(tmp_path: Path, monkeypatch):
    import io
    import zipfile
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.setattr("hermes_swarm.cli._file_secret", lambda _name: "")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("hermes_swarm.model_catalog.read_provider_key", lambda _home, _provider: "")
    seen: dict[str, bytes] = {}

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            if self.path.endswith("/v1/chat/completions"):
                seen["body"] = raw
                payload = b'{"choices":[{"message":{"role":"assistant","content":"li os arquivos"}}]}'
                self.send_response(200)
            else:
                payload = b'{"object":"hermes.session"}'
                self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    home = tmp_path / "hermes"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        f"http://127.0.0.1:{gateway.server_address[1]}",
        "panel-gateway-key",
        hermes_home=home,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("spec.md", "# spec\n\nDataForSEO\n")
        for index in range(40):
            zipped.writestr(f"tela-{index:02d}.png", b"\x89PNG-screen")
    boundary = "----staged"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"session\"\r\n\r\npanel:general\r\n".encode()
        + f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"telas.zip\"\r\nContent-Type: application/zip\r\n\r\n".encode()
        + archive.getvalue()
        + f"\r\n--{boundary}--\r\n".encode()
    )
    upload = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/attachments",
        data=body,
        method="POST",
        headers={"Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(upload, timeout=10) as response:
        staged = json.loads(response.read().decode())
    assert staged["images"] == 40
    assert any(item["name"].endswith("spec.md") for item in staged["files"])
    stored = list((home / "attachments").rglob("spec.md"))
    assert stored and stored[0].is_file()
    assert len(list((home / "attachments").rglob("*.png"))) == 40
    chat = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps({
            "agent": "general",
            "message": "leia o zip",
            "session": "panel:general",
            "staged": staged["id"],
            "progress": "a" * 32,
        }).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(chat, timeout=20) as response:
        reply = json.loads(response.read().decode())
    assert "Files saved on the Hermes host" in reply["reply"]
    assert "spec.md" in reply["reply"]
    assert b"spec.md" in seen["body"]
    assert b"/opt/data/attachments/" in seen["body"]
    progress = json.loads((home / "swarm-bot" / "progress" / f"{'a' * 32}.json").read_text(encoding="utf-8"))
    assert progress["phase"]
    server.shutdown()
    gateway.shutdown()


def test_owner_session_lasts_thirty_days_and_sign_out_revokes_it(tmp_path: Path):
    import time

    from hermes_swarm.bot_ui import read_session, sign_session
    from hermes_swarm.public_origin import SESSION_MAX_AGE

    secret = b"session-secret"
    issued = 1_700_000_000
    token = sign_session(secret, "diogo", now=issued)
    assert read_session(secret, token, now=issued + 60 * 60 * 12 + 1) == "diogo"
    assert read_session(secret, token, now=issued + SESSION_MAX_AGE - 1) == "diogo"
    with pytest.raises(BotUIError):
        read_session(secret, token, now=issued + SESSION_MAX_AGE)
    assert SESSION_MAX_AGE == 30 * 24 * 60 * 60

    home = tmp_path / "home"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", secret, "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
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
            return exc.code, exc.read().decode(), exc.headers.get("Set-Cookie") or ""

    try:
        status, _body, _cookie = call("/api/me")
        assert status == 401
        status, body, cookie = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
        assert status == 200
        assert "ui-pass" not in body
        assert "ui-pass" not in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie
        assert "Max-Age=2592000" in cookie
        assert "Secure" not in cookie
        pair = cookie.split(";", 1)[0]
        status, body, _cookie = call("/api/me", cookie=pair)
        assert status == 200
        me = json.loads(body)
        assert me["username"] == "diogo"
        assert me["name"] == "Diogo"
        assert "ui-pass" not in body
        status, body, cleared = call("/api/logout", {}, pair, "POST")
        assert status == 200
        assert "Max-Age=0" in cleared
        assert "ui-pass" not in body
        status, _body, _cookie = call("/api/me", cookie=pair)
        assert status == 401
        time.sleep(1.1)
        status, _body, again = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
        assert status == 200
        fresh = again.split(";", 1)[0]
        status, body, _cookie = call("/api/me", cookie=fresh)
        assert status == 200
        assert json.loads(body)["name"] == "Diogo"
        page = (repo_root() / "web/swarm-bot/index.html").read_text(encoding="utf-8")
        script = (repo_root() / "web/swarm-bot/app.js").read_text(encoding="utf-8")
        worker = (repo_root() / "web/swarm-bot/sw.js").read_text(encoding="utf-8")
        assert 'id="account"' in page
        assert 'id="sign-out"' in page
        assert "Hermes skills" not in page
        assert "restart Hermes" not in page
        assert "async function restoreSession(" in script
        assert "restoreSession();" in script
        assert "Installed by us" not in script
        assert "Native (Hermes)" not in script
        assert "Hermes skills" not in script
        assert '"Custom"' in script
        assert '"Native"' in script
        assert 'const CACHE = "swarm-bot-80"' in worker
        assert "Recording… tap again to stop" in script
        assert "A gravar" not in script
        assert "Transcribing…" in script
    finally:
        server.shutdown()
