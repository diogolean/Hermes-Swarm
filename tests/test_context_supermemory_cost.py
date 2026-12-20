"""Supermemory, context compaction, and today's usage."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.context_compact import (
    append_usage,
    compact_agent,
    context_status,
    cost_usd,
    estimate_tokens,
    save_agent_settings,
    usage_today,
)
from hermes_swarm.hermes_transcript import append_assistant_note, db_for_profile, resolve_chat_target
from hermes_swarm.link_store import save_api, set_grant
from hermes_swarm.supermemory_client import DISCONNECTED, supermemory_add, supermemory_search, supermemory_status


class Body:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()
        self.status = 200

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _agent() -> Agent:
    return Agent(id="developer", name="Developer", description="", instructions="")


def _seed(home: Path, texts: list[str]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    agent = _agent()
    profile, session = resolve_chat_target(home, agent)
    db = db_for_profile(home, profile)
    db.parent.mkdir(parents=True, exist_ok=True)
    for index, text in enumerate(texts):
        append_assistant_note(db, session, text, key=f"seed-{index}")


def test_supermemory_key_lookup_and_disconnected(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERMEMORY_API_KEY", raising=False)
    assert supermemory_status(tmp_path, "developer")["connected"] is False
    missed = supermemory_search(tmp_path, "developer", "hello")
    assert missed["error"] == DISCONNECTED
    save_api(tmp_path, ident="", name="Supermemory key", key="sm-test-key", grant_agent="developer")
    assert supermemory_status(tmp_path, "developer")["status"] == "Connected"
    seen = {}

    def opener(request, timeout=20):
        del timeout
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        if request.full_url.endswith("/v3/search"):
            return Body({"results": [{"id": "1", "content": "remembered"}]})
        return Body({"id": "doc-1"})

    found = supermemory_search(tmp_path, "developer", "hello", opener=opener)
    assert found["results"][0]["content"] == "remembered"
    assert "sm-test-key" not in json.dumps(found)
    saved = supermemory_add(tmp_path, "developer", "note", opener=opener)
    assert saved["ok"] is True
    assert seen["url"].endswith("/v3/documents")


def test_compact_keeps_recent_turns_and_settings(tmp_path):
    home = tmp_path / "home"
    _seed(home, [f"turn {index} " + ("word " * 40) for index in range(6)])
    save_agent_settings(home, "developer", {"ponytail": True, "graphify": False, "supermemory_autosave": False})
    status = context_status(home, _agent())
    assert status["messages"] >= 6
    assert status["ponytail"]["enabled"] is True
    assert status["tokens"] > 0
    result = compact_agent(home, _agent(), keep=4)
    assert result["compacted"] is True
    assert result["saved_tokens"] > 0
    assert result["after_tokens"] < result["before_tokens"]
    again = context_status(home, _agent())
    assert again["messages"] <= 5
    assert again["last_compacted_at"]
    path = home / "swarm-bot" / "context-settings.json"
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o640


def test_usage_today_math_and_empty(tmp_path):
    empty = usage_today(tmp_path)
    assert empty["tokens"] == 0
    assert empty["usd"] == 0
    append_usage(tmp_path, agent="developer", model="deepseek-flash", prompt_tokens=1_000_000, completion_tokens=1_000_000)
    today = usage_today(tmp_path)
    assert today["prompt_tokens"] == 1_000_000
    assert today["completion_tokens"] == 1_000_000
    assert today["usd"] == cost_usd("deepseek-flash", 1_000_000, 1_000_000)
    assert today["usd"] == 0.75
    assert today["by_agent"]["developer"]["tokens"] == 2_000_000
    from hermes_swarm.context_compact import usage_periods

    periods = usage_periods(tmp_path)
    assert periods["today"]["available"] is True
    assert periods["today"]["tokens"] == 2_000_000
    assert periods["days_7"]["available"] is True
    assert periods["days_30"]["tokens"] == 2_000_000
    empty_periods = usage_periods(tmp_path / "missing")
    assert empty_periods["today"]["available"] is False
    assert empty_periods["days_7"]["usd"] is None


def test_panel_context_and_usage_endpoints(tmp_path):
    home = tmp_path / "home"
    _seed(home, [f"hello {index}" for index in range(6)])
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(path, payload=None, cookie="", method="GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode())

    try:
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        status, body = call("/api/usage/today", cookie=cookie)
        assert status == 200
        assert body["tokens"] == 0
        assert body["usd"] == 0
        assert body["periods"]["today"]["available"] is False
        assert body["periods"]["days_7"]["available"] is False
        assert body["periods"]["days_30"]["available"] is False
        status, body = call("/api/context/status?agent=developer", cookie=cookie)
        assert status == 200
        assert body["messages"] >= 6
        status, body = call("/api/context/compact", {"agent": "developer"}, cookie, "POST")
        assert status == 200
        assert body["ok"] is True
        page = Path(__file__).resolve().parents[1] / "web" / "swarm-bot"
        assert 'id="compact-arm"' in (page / "index.html").read_text(encoding="utf-8")
        assert 'id="usage-today"' in (page / "index.html").read_text(encoding="utf-8")
        assert 'const CACHE = "swarm-bot-68"' in (page / "sw.js").read_text(encoding="utf-8")
        plugin = (Path(__file__).resolve().parents[1] / "plugins" / "swarm-bot" / "__init__.py").read_text(encoding="utf-8")
        assert "supermemory_search" in plugin and "supermemory_add" in plugin
    finally:
        server.shutdown()
