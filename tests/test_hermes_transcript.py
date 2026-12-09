"""The panel and a Telegram topic share one Hermes session."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.google_connect import load_google_client, write_hermes_token
from hermes_swarm.hermes_transcript import (
    append_turn,
    bind_thread,
    clear_panel_session_context,
    deactivate_message,
    delete_panel_message,
    find_thread_session,
    read_transcript,
    read_transcript_page,
    resolve_chat_target,
    save_panel_export_link,
    save_panel_run_link,
    telegram_session_key,
)


def _db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "create table sessions (id text primary key, source text, thread_id text, session_key text, chat_id text, chat_type text, profile_name text, message_count integer, last_activity_at real)"
    )
    connection.execute(
        "create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer)"
    )
    connection.execute(
        "insert into sessions (id, source, thread_id, session_key, chat_id, chat_type, profile_name, message_count, last_activity_at) values ('tg-general', 'telegram', '1', 'agent:main:telegram:group:chat:1', 'chat', 'group', 'default', 1, 10)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('tg-general', 'user', 'from telegram', 1, 1)"
    )
    connection.commit()
    connection.close()


def test_env_file_value_is_read_and_not_required_in_the_process(tmp_path: Path):
    from hermes_swarm.bot_ui import secret_from_env_file

    path = tmp_path / ".env"
    path.write_text("TELEGRAM_PHONE=15550001111\n# TELEGRAM_API_HASH=\nTELEGRAM_API_ID=10001\n", encoding="utf-8")
    assert secret_from_env_file("TELEGRAM_API_ID", path) == "10001"
    assert secret_from_env_file("TELEGRAM_API_HASH", path) == ""
    assert secret_from_env_file("TELEGRAM_PHONE", tmp_path / "missing.env") == ""


def test_topic_map_fills_general_and_named_agents():
    from hermes_swarm.bot_agents import builtin_agents
    from hermes_swarm.bot_host import apply_topic_map

    agents = {agent.id: agent for agent in builtin_agents()}
    assert apply_topic_map(agents, {"General": "1", "Developer": "5", "UI Reverse": "24"})
    assert agents["general"].topic_id == "1"
    assert agents["developer"].topic_id == "5"
    assert not apply_topic_map(agents, {"General": "1"})


def test_sidebar_preview_is_the_last_message(tmp_path: Path):
    from hermes_swarm.hermes_transcript import latest_preview

    _db(tmp_path / "state.db")
    connection = sqlite3.connect(tmp_path / "state.db")
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('tg-general', 'assistant', 'linha um\ncontinua aqui no histórico', 2, 1)"
    )
    connection.commit()
    connection.close()
    agent = Agent(id="general", name="Cadu", description="não usar esta descrição", instructions="", topic_id="1")
    preview = latest_preview(tmp_path, agent)
    assert preview == "linha um continua aqui no histórico"
    assert "descrição" not in preview
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    directory.agents["general"].topic_id = "1"
    assert directory.present(directory.agents["general"])["preview"] == preview


def test_panel_uses_the_telegram_topic_session(tmp_path: Path):
    _db(tmp_path / "state.db")
    agent = Agent(id="general", name="General", description="", instructions="", topic_id="1")
    profile, session_id = resolve_chat_target(tmp_path, agent)
    assert profile == "default"
    assert session_id == "tg-general"
    assert read_transcript(tmp_path / "state.db", session_id) == [{"role": "user", "text": "from telegram"}]


def test_read_transcript_page_returns_newest_window_and_older_pages(tmp_path: Path):
    db = tmp_path / "state.db"
    _db(db)
    connection = sqlite3.connect(db)
    for index in range(2, 52):
        role = "assistant" if index % 2 == 0 else "user"
        connection.execute(
            "insert into messages (session_id, role, content, timestamp, active) values ('tg-general', ?, ?, ?, 1)",
            (role, f"msg-{index}", float(index)),
        )
    connection.commit()
    connection.close()
    first = read_transcript_page(db, "tg-general", limit=10)
    messages = first["messages"]
    assert first["has_more"] is True
    assert len(messages) == 10
    assert messages[0]["text"] == "msg-42"
    assert messages[-1]["text"] == "msg-51"
    older = read_transcript_page(db, "tg-general", limit=10, before_id=int(messages[0]["id"]))
    assert older["has_more"] is True
    assert older["messages"][0]["text"] == "msg-32"


def test_clear_panel_session_context_soft_deletes_all_rows(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    _db(db)
    agent = Agent(id="general", name="G", description="", instructions="", topic_id="1")
    append_turn(db, "tg-general", "one", "reply-one")
    append_turn(db, "tg-general", "two", "reply-two")
    result = clear_panel_session_context(home, agent)
    assert result["messages_cleared"] >= 2
    assert read_transcript(db, "tg-general") == []


def test_deactivate_message_hides_row_from_context(tmp_path: Path):
    db = tmp_path / "state.db"
    _db(db)
    append_turn(db, "tg-general", "keep-me", "reply-a")
    append_turn(db, "tg-general", "drop-me", "reply-b")
    page = read_transcript_page(db, "tg-general", limit=20)
    drop_id = next(item["id"] for item in page["messages"] if item["text"] == "drop-me")
    assert deactivate_message(db, "tg-general", drop_id)
    after = read_transcript(db, "tg-general")
    assert all(item["text"] != "drop-me" for item in after)
    assert any(item["text"] == "keep-me" for item in after)


def test_delete_panel_message_removes_linked_export_file(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    _db(db)
    agent = Agent(id="general", name="G", description="", instructions="", topic_id="1")
    message_id = append_turn(db, "tg-general", "build md", "# BUILD.md\nlong body " * 10)
    assert message_id
    out_dir = home / "attachments" / "panel-general" / "outputs"
    out_dir.mkdir(parents=True)
    out_file = out_dir / "BUILD.md"
    out_file.write_text("export", encoding="utf-8")
    save_panel_export_link(
        home,
        agent.id,
        message_id,
        {
            "name": "BUILD.md",
            "path": "panel-general/outputs/BUILD.md",
            "url": "/api/agent-panel/file?agent=general&path=panel-general/outputs/BUILD.md",
            "kind": "md",
        },
    )
    result = delete_panel_message(home, agent, message_id)
    assert result["ok"] is True
    assert result["removed_export_file"] is True
    assert not out_file.is_file()
    remaining = read_transcript(db, "tg-general")
    assert any(item["text"] == "build md" for item in remaining)
    assert not any("long body" in item["text"] for item in remaining)


def test_append_turn_updates_same_run_instead_of_duplicating(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    _db(db)
    first = append_turn(db, "tg-general", "user-a", "reply-v1")
    save_panel_run_link(home, "general", first, "run-abc")
    second = append_turn(db, "tg-general", "user-b", "reply-v2", home=home, agent_id="general", run_id="run-abc")
    assert first == second
    page = read_transcript_page(db, "tg-general", limit=10)
    assistants = [row for row in page["messages"] if row["role"] == "assistant"]
    assert len(assistants) == 1
    assert assistants[0]["text"] == "reply-v2"


def test_a_repeated_reply_is_kept_when_the_user_text_is_new(tmp_path: Path):
    db = tmp_path / "state.db"
    _db(db)
    append_turn(db, "tg-general", "first", "pong")
    append_turn(db, "tg-general", "second", "pong")
    stored = read_transcript(db, "tg-general")
    assert [item["text"] for item in stored if item["role"] == "user"][-2:] == ["first", "second"]
    append_turn(db, "tg-general", "second", "pong")
    assert [item["text"] for item in read_transcript(db, "tg-general") if item["role"] == "user"].count("second") == 1


def test_new_topic_row_uses_the_hermes_session_key(tmp_path: Path):
    db = tmp_path / "state.db"
    _db(db)
    bind_thread(db, "swarm-developer", "developer", "chat", "5")
    assert find_thread_session(db, "5") == "swarm-developer"
    assert telegram_session_key("developer", "chat", "5") == "agent:developer:telegram:group:chat:5"
    connection = sqlite3.connect(db)
    stored = connection.execute("select session_key from sessions where id = 'swarm-developer'").fetchone()[0]
    connection.close()
    assert stored == "agent:developer:telegram:group:chat:5"


def test_transcript_endpoint_reads_state_db(tmp_path: Path):
    home = tmp_path / "home"
    _db(home / "state.db")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    directory.agents["general"].topic_id = "1"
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
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcript?agent=general",
        headers={"Cookie": cookie},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        body = json.loads(response.read().decode())
    assert body["session"] == "tg-general"
    assert body["has_more"] is False
    assert body["messages"] == [{"id": "1", "role": "user", "text": "from telegram"}]
    script = (Path(__file__).parents[1] / "web/swarm-bot/app.js").read_text(encoding="utf-8")
    stored = [line.strip() for line in script.splitlines() if "sessionStorage" in line]
    assert stored == [
        'if (sessionStorage.getItem("swarm-build") === build) return;',
        'sessionStorage.setItem("swarm-build", build);',
    ]
    server.shutdown()


def test_panel_reply_is_written_onto_the_telegram_session(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("hermes_swarm.model_catalog.read_provider_key", lambda _home, _provider: "")

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            payload = b'{"choices":[{"message":{"content":"pong"}}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    _db(home / "state.db")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    directory.agents["general"].topic_id = "1"
    directory.chat_id = "chat"
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        f"http://127.0.0.1:{gateway.server_address[1]}",
        "panel-key",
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
    chat = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps({"agent": "general", "message": "Reply with pong.", "session": "panel"}).encode(),
        headers={"Cookie": cookie, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(chat, timeout=5) as response:
        body = json.loads(response.read().decode())
    assert body["session"] == "tg-general"
    assert body["reply"].startswith("pong")
    assert "did not return model metadata" in body["reply"]
    assert read_transcript(home / "state.db", "tg-general")[-1]["text"].startswith("pong")
    server.shutdown()
    gateway.shutdown()


def test_google_client_file_and_token_file_stay_unprinted(tmp_path: Path):
    client = tmp_path / "google-client.json"
    client.write_text(
        json.dumps({"installed": {"client_id": "desktop-client", "client_secret": "desktop-secret"}}),
        encoding="utf-8",
    )
    found_id, found_secret = load_google_client(client, lambda _name: "")
    assert found_id == "desktop-client"
    assert found_secret == "desktop-secret"
    home = tmp_path / "hermes"
    write_hermes_token(home, found_id, found_secret, "access-token", "refresh-token")
    path = home / "google_token.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["type"] == "authorized_user"
    assert stored["refresh_token"] == "refresh-token"
