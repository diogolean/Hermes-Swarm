"""Header modes, reply choices, and live-notice dedupe."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server


def test_ui_keeps_mode_and_composer_contract():
    root = Path(__file__).resolve().parents[1] / "web" / "swarm-bot"
    html = (root / "index.html").read_text(encoding="utf-8")
    script = (root / "app.js").read_text(encoding="utf-8")
    css = (root / "app.css").read_text(encoding="utf-8")
    assert 'id="mode-obliterated"' in html
    assert "▲ Advanced" in html
    assert html.find('id="usage-today"') < html.find('id="mode-obliterated"') < html.find('id="model-pill"')
    chips = html[html.find('class="input-chips"'):html.find('class="input-actions"')]
    assert chips.find('id="compact-arm"') < chips.find('id="access-arm"') < chips.find('id="swarm-arm"') < chips.find('id="council-arm"') < chips.find('id="qa-arm"')
    assert ">Supervised<" in html
    assert ">Compact<" in html
    assert ">QA Judge<" in html
    assert "Ask</span>" not in html
    assert "Cmp</span>" not in html
    assert "message_id" in script and "chatHistory().some" in script
    assert "reply-choice" in script
    assert ".usage-label { display: none; }" in css
    assert 'const CACHE = "swarm-bot-68"' in (root / "sw.js").read_text(encoding="utf-8")


def test_runpod_status_does_not_start_and_start_requires_confirm(tmp_path, monkeypatch):
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request.full_url)
        raise AssertionError("RunPod must not be contacted without confirmation")

    home = tmp_path / "home"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    server.urlopen = opener
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]

    def call(path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="GET" if payload is None else "POST")
        req.add_header("Cookie", cookie)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    try:
        status, body = call("/api/runpod/status")
        assert status == 200
        assert body["running"] is False
        assert body["models"]["obliterated"]["configured"] is False
        assert body["models"]["advanced"]["configured"] is False
        assert body["cost_per_hr"] == "0.24"
        status, body = call("/api/runpod/start", {"confirm": False})
        assert status == 400
        assert calls == []
    finally:
        server.shutdown()
