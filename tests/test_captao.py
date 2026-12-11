"""Telegram /captao and the separate captain bot."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

from hermes_swarm.captains import CaptainHub
from hermes_swarm.captao import (
    captain_bot_mode,
    consume_captao,
    poll_captain_bot_once,
    sender_allowed,
    telegram_chunks,
)


def _env(home: Path, token: str = "herdz-bot") -> None:
    secret = home / "secrets"
    secret.mkdir(parents=True, exist_ok=True)
    (secret / "telegram.env").write_text(
        f"TELEGRAM_ALLOWED_USER_IDS=42\nTELEGRAM_CHAT_ID=-100200\nTELEGRAM_BOT_TOKEN={token}\n",
        encoding="utf-8",
    )


def _db(home: Path) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(home / "state.db")
    connection.execute("create table if not exists sessions (id text, thread_id text, user_id text, chat_id text)")
    connection.execute(
        "create table if not exists messages (id integer, session_id text, role text, content text, platform_message_id text)"
    )
    return connection


def _message(connection: sqlite3.Connection, row_id: int, text: str, *, user: str, chat: str, thread: str = "4", message_id: str = "") -> None:
    connection.execute("insert into sessions values (?, ?, ?, ?)", (f"s{row_id}", thread, user, chat))
    connection.execute(
        "insert into messages values (?, ?, 'user', ?, ?)",
        (row_id, f"s{row_id}", text, message_id),
    )
    connection.commit()


def _online(home: Path) -> CaptainHub:
    hub = CaptainHub(home / "swarm-bot" / "captains.json")
    hub.register("tok", "captao", "wsl", [])
    return hub


def _boot(home: Path, hub: CaptainHub) -> None:
    assert consume_captao(home, hub, send=lambda *_args: None) == 0


def test_chunks_stop_at_three_and_note_the_rest():
    assert telegram_chunks("a" * 4000) == ["a" * 4000]
    parts = telegram_chunks("a" * 4001)
    assert len(parts) == 2
    assert all(len(part) <= 4000 for part in parts)
    huge = telegram_chunks("b" * 12001)
    assert len(huge) == 3
    assert all(len(part) <= 4000 for part in huge)
    assert huge[-1].endswith("…(truncated)")
    assert len("".join(huge)) < 12001


def test_allowlist_accepts_the_user_dm_and_the_forum_only():
    allowed = {"42"}
    groups = {"-100200"}
    assert sender_allowed("42", "42", allowed, groups)
    assert sender_allowed("42", "-100200", allowed, groups)
    assert not sender_allowed("7", "7", allowed, groups)
    assert not sender_allowed("7", "-100200", allowed, groups)
    assert sender_allowed("42", "-1009", allowed, groups, only_chats={"-1009"})
    assert not sender_allowed("42", "42", allowed, groups, only_chats={"-1009"})


def test_existing_captao_is_not_replayed(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    _message(connection, 1, "/captao already there", user="42", chat="-100200", message_id="1")
    hub = _online(home)
    sent: list[str] = []
    assert consume_captao(home, hub, send=lambda *_args: sent.append("x")) == 0
    assert hub.snapshot()["tasks"] == []
    assert sent == []


def test_allowlist_blocks_a_stranger_and_empty_or_long_text(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    hub = _online(home)
    _boot(home, hub)
    _message(connection, 2, "/captao secret", user="7", chat="7", message_id="2")
    _message(connection, 3, "/captao", user="42", chat="42", message_id="3")
    _message(connection, 4, "/captao " + ("x" * 8001), user="42", chat="-100200", message_id="4")
    sent: list[str] = []
    consume_captao(home, hub, send=lambda _bot, _chat, _thread, text: sent.append(text))
    assert hub.snapshot()["tasks"] == []
    assert sent == [
        "Send /captao and the message.",
        "That message is longer than 8000 characters.",
    ]
    consume_captao(home, hub, send=lambda _bot, _chat, _thread, text: sent.append(text))
    assert sent == [
        "Send /captao and the message.",
        "That message is longer than 8000 characters.",
    ]


def test_offline_replies_once_and_does_not_queue(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    hub = CaptainHub(home / "swarm-bot" / "captains.json")
    _boot(home, hub)
    _message(connection, 5, "/captao ping", user="42", chat="-100200", message_id="5")
    sent: list[str] = []
    consume_captao(home, hub, send=lambda _bot, _chat, _thread, text: sent.append(text))
    consume_captao(home, hub, send=lambda _bot, _chat, _thread, text: sent.append(text))
    assert hub.snapshot()["tasks"] == []
    assert sent == ["captain captao is offline"]


def test_result_is_chunked_once_and_skips_the_log(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    hub = _online(home)
    _boot(home, hub)
    _message(connection, 6, "/captao hello", user="42", chat="-100200", thread="9", message_id="6")
    sent: list[tuple[str, str, str]] = []
    consume_captao(home, hub, send=lambda bot, chat, thread, text: sent.append((bot, chat, thread, text)))
    assert sent == []
    task = hub.snapshot()["tasks"][0]
    captain = next(row for row in hub.snapshot()["captains"] if row["name"] == "captao")
    hub.update(captain["id"], "tok", task["id"], "running", log="SECRET-LOG still running")
    consume_captao(home, hub, send=lambda bot, chat, thread, text: sent.append((bot, chat, thread, text)))
    assert sent == []
    hub.update(captain["id"], "tok", task["id"], "done", result="b" * 12001, log="SECRET-LOG")
    consume_captao(home, hub, send=lambda bot, chat, thread, text: sent.append((bot, chat, thread, text)))
    consume_captao(home, hub, send=lambda bot, chat, thread, text: sent.append((bot, chat, thread, text)))
    assert len(sent) == 3
    assert [chat for _bot, chat, _thread, _text in sent] == ["-100200", "-100200", "-100200"]
    assert sent[-1][3].endswith("…(truncated)")
    joined = "\n".join(text for *_rest, text in sent)
    assert "SECRET-LOG" not in joined
    assert "running" not in joined


def test_spool_and_database_row_queue_one_task(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    hub = _online(home)
    _boot(home, hub)
    _message(connection, 8, "/captao from db", user="42", chat="42", message_id="8")
    spool = home / "swarm-bot" / "captao-inbox.jsonl"
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_text(
        json.dumps({"user_id": "42", "chat_id": "42", "thread_id": "", "message_id": "8", "prompt": "from db"}) + "\n",
        encoding="utf-8",
    )
    consume_captao(home, hub, send=lambda *_args: None)
    assert len(hub.snapshot()["tasks"]) == 1
    assert hub.snapshot()["tasks"][0]["prompt"] == "from db"


def test_captain_bot_stays_off_when_it_is_the_herdz_token(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home, token="same-token")
    (home / "secrets" / "captain-bot.env").write_text("CAPTAIN_BOT_TOKEN=same-token\n", encoding="utf-8")
    assert captain_bot_mode(home) == "conflict"
    called = {"n": 0}

    def opener(_request, timeout=30):
        del timeout
        called["n"] += 1
        raise AssertionError("getUpdates")

    hub = _online(home)
    assert poll_captain_bot_once(home, hub, opener=opener) == 0
    assert called["n"] == 0
    assert hub.snapshot()["tasks"] == []


def test_dedicated_bot_forwards_text_after_the_backlog(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home, token="herdz-bot")
    (home / "secrets" / "captain-bot.env").write_text(
        "CAPTAIN_BOT_TOKEN=captain-bot\nCAPTAIN_BOT_ALLOWED_USER_IDS=42\n",
        encoding="utf-8",
    )
    hub = _online(home)
    _boot(home, hub)
    batches = [
        [{"update_id": 4, "message": {"message_id": 1, "from": {"id": 42}, "chat": {"id": 42}, "text": "old"}}],
        [{"update_id": 5, "message": {"message_id": 2, "from": {"id": 7}, "chat": {"id": 7}, "text": "nope"}}],
        [{"update_id": 6, "message": {"message_id": 3, "from": {"id": 42}, "chat": {"id": 42}, "text": "hello captain"}}],
    ]

    class Response:
        def __init__(self, body: dict) -> None:
            self._body = json.dumps(body).encode()

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    def opener(request, timeout=30):
        del timeout
        assert "captain-bot" in request.full_url
        assert "herdz-bot" not in request.full_url
        body = {"ok": True, "result": batches.pop(0)}
        return Response(body)

    assert poll_captain_bot_once(home, hub, opener=opener) == 0
    assert poll_captain_bot_once(home, hub, opener=opener) == 0
    assert poll_captain_bot_once(home, hub, opener=opener) == 1
    prompts = [task["prompt"] for task in hub.snapshot()["tasks"]]
    assert prompts == ["hello captain"]


def test_reply_uses_sendmessage_with_the_topic_and_not_the_log(tmp_path: Path):
    home = tmp_path / "hermes"
    _env(home)
    connection = _db(home)
    hub = _online(home)
    _boot(home, hub)
    _message(connection, 11, "/captao in topic", user="42", chat="-100200", thread="9", message_id="11")
    bodies: list[dict] = []

    class Response:
        def read(self) -> bytes:
            return b'{"ok": true, "result": {}}'

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    def opener(request, timeout=30):
        del timeout
        if request.data:
            bodies.append(json.loads(request.data.decode()))
        return Response()

    consume_captao(home, hub, opener=opener)
    assert bodies == []
    task = hub.snapshot()["tasks"][0]
    captain = next(row for row in hub.snapshot()["captains"] if row["name"] == "captao")
    hub.update(captain["id"], "tok", task["id"], "done", result="pane says hi", log="SECRET-LOG")
    consume_captao(home, hub, opener=opener)
    assert bodies == [{"chat_id": -100200, "message_thread_id": 9, "text": "pane says hi"}]


def test_plugin_captao_returns_nothing_and_spools_the_prompt(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERMES_SWARM_HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "gateway-bot-token")
    spec = importlib.util.spec_from_file_location(
        "swarm_bot_plugin",
        Path(__file__).parents[1] / "plugins" / "swarm-bot" / "__init__.py",
    )
    assert spec and spec.loader
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    class Source:
        user_id = "42"
        chat_id = "-100200"
        thread_id = "4"
        message_id = "15"

    assert plugin._captao("hello there", source=Source()) is None
    spool = (tmp_path / "swarm-bot" / "captao-inbox.jsonl").read_text(encoding="utf-8")
    assert "hello there" in spool
    assert "gateway-bot-token" not in spool

    class Context:
        def __init__(self) -> None:
            self.names: list[str] = []

        def register_command(self, name, **kwargs):
            if kwargs.get("busy_policy") and name == "captao":
                self.names.append(name + ":dispatch")
                return None
            self.names.append(name)
            return None

    context = Context()
    plugin.register(context)
    assert "captao:dispatch" in context.names
