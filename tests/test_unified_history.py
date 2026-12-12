"""Unified HERDZ history: every channel, one canonical thread, no captain profile."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.hermes_transcript import (
    append_turn,
    context_for,
    import_external_turns,
    list_sessions,
    read_transcript,
    resolve_chat_target,
)


def _schema(path: Path, *, platform_ids: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "create table sessions (id text primary key, source text, thread_id text, session_key text, chat_id text, chat_type text, profile_name text, message_count integer, started_at real, last_activity_at real)"
    )
    platform = ", platform_message_id text" if platform_ids else ""
    connection.execute(
        "create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer"
        + platform
        + ")"
    )
    connection.commit()
    connection.close()


def _agents() -> list[Agent]:
    return [
        Agent(id="general", name="HERDZ", description="", instructions="", topic_id="1"),
        Agent(id="research", name="Research", description="", instructions="", topic_id="3"),
        Agent(id="captain-first-mate", name="Captain", description="", instructions="", topic_id="9"),
    ]


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    _schema(home / "state.db")
    connection = sqlite3.connect(home / "state.db")
    connection.execute("pragma journal_mode=wal")
    connection.execute(
        "insert into sessions (id, source, thread_id, profile_name, message_count, last_activity_at) values ('tg-general', 'telegram', '1', 'default', 99, 10)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('tg-general', 'user', 'from telegram', 1, 1)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('local-orphan', 'user', 'from the cli', 40, 1)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('local-orphan', 'assistant', 'cli reply', 41, 1)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('dm-diogo', 'user', 'direct message', 30, 1)"
    )
    connection.execute(
        "insert into sessions (id, source, thread_id, profile_name, message_count, last_activity_at) values ('dm-diogo', 'telegram', null, 'default', 0, 30)"
    )
    connection.commit()
    connection.close()
    _schema(home / "profiles" / "research" / "state.db")
    connection = sqlite3.connect(home / "profiles" / "research" / "state.db")
    connection.execute(
        "insert into sessions (id, source, profile_name, message_count, last_activity_at) values ('local-old', 'oneshot', 'research', 0, 20)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('local-old', 'user', 'old cli question', 20, 1)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('local-old', 'assistant', 'old cli answer', 21, 1)"
    )
    connection.commit()
    connection.close()
    _schema(home / "profiles" / "captain-first-mate" / "state.db")
    connection = sqlite3.connect(home / "profiles" / "captain-first-mate" / "state.db")
    connection.execute(
        "insert into sessions (id, source, profile_name, message_count, last_activity_at) values ('cap', 'telegram', 'captain-first-mate', 1, 100)"
    )
    connection.execute(
        "insert into messages (session_id, role, content, timestamp, active) values ('cap', 'user', 'captain-only-phrase', 100, 1)"
    )
    connection.commit()
    connection.close()
    return home


def test_list_includes_orphans_dms_and_cli_and_skips_captain(tmp_path: Path):
    home = _home(tmp_path)
    rows = list_sessions(home, agents=_agents())
    ids = {row["id"] for row in rows}
    assert "default:tg-general" in ids
    assert "default:local-orphan" in ids
    assert "default:dm-diogo" in ids
    assert "research:local-old" in ids
    assert all(not str(row["id"]).startswith("captain-first-mate:") for row in rows)
    assert all("captain-only-phrase" not in str(row.get("preview") or "") for row in rows)
    general = next(row for row in rows if row["id"] == "default:tg-general")
    assert general["badge"] == "telegram"
    assert general["canonical"] is True
    assert general["message_count"] == 1
    assert general["agent"] == "general"
    orphan = next(row for row in rows if row["id"] == "default:local-orphan")
    assert orphan["badge"] == "cli"
    assert orphan["message_count"] == 2
    dm = next(row for row in rows if row["id"] == "default:dm-diogo")
    assert dm["badge"] == "telegram"
    cli = next(row for row in rows if row["id"] == "research:local-old")
    assert cli["badge"] == "cli"
    assert cli["agent"] == "research"
    wal = Path(str(home / "state.db") + "-wal")
    assert wal.is_file() or (home / "state.db").is_file()
    research_only = list_sessions(home, agent_id="research", agents=_agents())
    assert {row["id"] for row in research_only} == {"research:local-old"}


def test_append_turn_is_idempotent_and_updates_the_session_row(tmp_path: Path):
    home = tmp_path / "home"
    db = home / "state.db"
    _schema(db, platform_ids=True)
    connection = sqlite3.connect(db)
    connection.execute(
        "insert into sessions (id, source, thread_id, profile_name, message_count, last_activity_at) values ('tg-general', 'telegram', '1', 'default', 1, 1)"
    )
    connection.commit()
    connection.close()
    first = append_turn(
        db,
        "tg-general",
        "ping",
        "pong",
        home=home,
        agent_id="general",
        platform_message_id="ask:same-key",
        profile_name="default",
    )
    second = append_turn(
        db,
        "tg-general",
        "ping",
        "pong",
        home=home,
        agent_id="general",
        platform_message_id="ask:same-key",
        profile_name="default",
    )
    assert first == second
    stored = read_transcript(db, "tg-general")
    assert stored == [{"role": "user", "text": "ping"}, {"role": "assistant", "text": "pong"}]
    connection = sqlite3.connect(db)
    source, count = connection.execute("select source, message_count from sessions where id = 'tg-general'").fetchone()
    connection.close()
    assert source == "telegram"
    assert count == 2
    sidecar = json.loads((home / "swarm-bot" / "turn-keys.json").read_text(encoding="utf-8"))
    assert sidecar["ask:same-key"]["message_id"] == first
    assert "ping" not in json.dumps(sidecar)
    assert "pong" not in json.dumps(sidecar)


def test_import_external_turns_is_idempotent(tmp_path: Path):
    home = _home(tmp_path)
    agents = _agents()
    _schema_session = home / "profiles" / "research" / "state.db"
    connection = sqlite3.connect(_schema_session)
    connection.execute(
        "insert into sessions (id, source, profile_name, message_count, last_activity_at) values ('swarm-research', 'panel', 'research', 0, 1)"
    )
    connection.commit()
    connection.close()
    # The topic session is empty, so the canonical target is the telegram thread once it exists.
    # Point research at the CLI session's profile db and a swarm id by clearing the topic.
    agents[1].topic_id = ""
    assert resolve_chat_target(home, agents[1]) == ("research", "swarm-research")
    first = import_external_turns(home, agents)
    assert first["inserted_turns"] == 2
    stored = read_transcript(home / "profiles" / "research" / "state.db", "swarm-research")
    assert [item["text"] for item in stored] == ["old cli question", "old cli answer"]
    second = import_external_turns(home, agents)
    assert second["inserted_turns"] == 0
    assert second["skipped"] >= 1
    again = read_transcript(home / "profiles" / "research" / "state.db", "swarm-research")
    assert again == stored


def test_context_accumulates_across_agents_and_skips_captain(tmp_path: Path):
    home = _home(tmp_path)
    agents = _agents()
    agents[1].topic_id = ""
    append_turn(
        home / "profiles" / "research" / "state.db",
        "swarm-research",
        "research question",
        "research found it",
        home=home,
        agent_id="research",
        profile_name="research",
    )
    built = context_for(home, agents[0], agents=agents, peer_budget_chars=2000)
    assert built["session"] == "tg-general"
    digest = str(built["peer_digest"])
    assert "research found it" in digest
    assert "captain-only-phrase" not in digest
    assert "from the cli" not in digest


def test_restore_owner_chowns_wal_when_root(tmp_path: Path, monkeypatch):
    from hermes_swarm.hermes_transcript import _restore_owner

    db = tmp_path / "state.db"
    db.write_bytes(b"")
    wal = Path(str(db) + "-wal")
    shm = Path(str(db) + "-shm")
    wal.write_bytes(b"")
    shm.write_bytes(b"")
    seen: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: seen.append((str(path), uid, gid)))
    _restore_owner(db, (10000, 10000))
    assert {Path(path).name for path, _uid, _gid in seen} == {"state.db", "state.db-wal", "state.db-shm"}
    assert {uid for _path, uid, _gid in seen} == {10000}
    seen.clear()
    monkeypatch.setattr(os, "geteuid", lambda: 10000)
    _restore_owner(db, (10000, 10000))
    assert seen == []


def test_append_turn_keeps_messages_when_the_session_row_cannot_be_written(tmp_path: Path):
    db = tmp_path / "state.db"
    connection = sqlite3.connect(db)
    connection.execute("create table sessions (id text primary key, source text not null, required_extra text not null)")
    connection.execute(
        "create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer)"
    )
    connection.commit()
    connection.close()
    message_id = append_turn(db, "swarm-general", "hi", "there")
    assert message_id
    assert read_transcript(db, "swarm-general")[-1]["text"] == "there"


def test_chat_history_helper_does_not_shadow_window_history():
    script = (Path(__file__).parents[1] / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
    assert "function history(" not in script
    assert "function chatHistory(" in script
    assert "history.replaceState" in script
    assert 'id="mic"' in (Path(__file__).parents[1] / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_conversations_transcript_and_ask_round_trip(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("hermes_swarm.model_catalog.read_provider_key", lambda _home, _provider: "")
    calls = {"n": 0, "saw_prior": False}

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            calls["n"] += 1
            if b"earlier research" in raw:
                calls["saw_prior"] = True
            payload = b'{"choices":[{"message":{"content":"pong"}}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    db = home / "profiles" / "research" / "state.db"
    _schema(db)
    append_turn(db, "swarm-research", "earlier research", "noted", home=home, agent_id="research", profile_name="research")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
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
    cookie = _login(port)
    listed = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/conversations?agent=research",
        headers={"Cookie": cookie},
    )
    with urllib.request.urlopen(listed, timeout=5) as response:
        conversations = json.loads(response.read().decode())["conversations"]
    assert any(row["id"] == "research:swarm-research" and row["canonical"] for row in conversations)
    ask = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ask",
        data=json.dumps({"agent": "research", "message": "next question", "idempotency_key": "k1"}).encode(),
        headers={"Cookie": cookie, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(ask, timeout=5) as response:
        body = json.loads(response.read().decode())
    assert body["duplicate"] is False
    assert body["reply"].startswith("pong")
    assert calls["saw_prior"] is True
    again = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ask",
        data=json.dumps({"agent": "research", "message": "next question", "idempotency_key": "k1"}).encode(),
        headers={"Cookie": cookie, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(again, timeout=5) as response:
        duplicate = json.loads(response.read().decode())
    assert duplicate["duplicate"] is True
    assert calls["n"] == 1
    transcript = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcript?agent=research",
        headers={"Cookie": cookie},
    )
    with urllib.request.urlopen(transcript, timeout=5) as response:
        page = json.loads(response.read().decode())
    texts = [item["text"] for item in page["messages"]]
    assert "earlier research" in texts
    assert any(item.startswith("pong") for item in texts)
    opened = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcript?agent=research&session=research:swarm-research",
        headers={"Cookie": cookie},
    )
    with urllib.request.urlopen(opened, timeout=5) as response:
        same = json.loads(response.read().decode())
    assert same["canonical"] is True
    bad = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcript?agent=research&session=../x",
        headers={"Cookie": cookie},
    )
    try:
        urllib.request.urlopen(bad, timeout=5)
        raise AssertionError("invalid session was accepted")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    monkeypatch.setenv("HERDZ_ASK_TOKEN", "herdz-test-token-value")
    denied = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ask",
        data=json.dumps({"agent": "research", "message": "nope", "idempotency_key": "k2"}).encode(),
        headers={"Authorization": "Bearer wrong-token-value", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(denied, timeout=5)
        raise AssertionError("bad bearer was accepted")
    except urllib.error.HTTPError as exc:
        assert exc.code == 401
    allowed = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ask",
        data=json.dumps({"agent": "research", "message": "via token", "idempotency_key": "k2"}).encode(),
        headers={"Authorization": "Bearer herdz-test-token-value", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(allowed, timeout=5) as response:
        token_body = json.loads(response.read().decode())
    assert token_body["reply"].startswith("pong")
    captain = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ask",
        data=json.dumps({"agent": "captain-first-mate", "message": "hi"}).encode(),
        headers={"Cookie": cookie, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(captain, timeout=5)
        raise AssertionError("captain ask was accepted")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    server.shutdown()
    gateway.shutdown()
