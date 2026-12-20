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
    assert 'const CACHE = "swarm-bot-71"' in (root / "sw.js").read_text(encoding="utf-8")
    assert "function fitChrome()" in script
    assert "--chrome-scale" in css
    assert "chipsBox.scrollWidth" in script
    assert "Turn on RunPod? US$0.24/hour" in html
    assert "askRunpodStart()" in script
    assert "button.disabled = false" in script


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
        assert "ComfyUI" in body["reason"]
        assert body["cost_per_hr"] == "0.24"
        status, body = call("/api/runpod/start", {"confirm": False})
        assert status == 400
        assert calls == []
    finally:
        server.shutdown()


class _Reply:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_runpod_chat_routes_only_when_a_model_endpoint_is_configured(tmp_path):
    from hermes_swarm.link_store import save_api, save_ssh, set_grant
    from hermes_swarm.runpod_chat import load_chat_modes

    home = tmp_path / "home"
    home.mkdir()
    assert load_chat_modes(home)["obliterated"]["configured"] is False
    chat_dir = home / "swarm-bot"
    chat_dir.mkdir()
    (chat_dir / "runpod-chat.json").write_text(
        json.dumps(
            {
                "obliterated": {
                    "id": "qwen-obliterated",
                    "base_url": "https://pod.example/v1",
                }
            }
        ),
        encoding="utf-8",
    )
    modes = load_chat_modes(home)
    assert modes["obliterated"]["configured"] is True
    assert modes["advanced"]["configured"] is False

    save_api(home, ident="runpod", name="runpod", key="rk-1")
    set_grant(home, "api", "runpod", "runpod-expert", True)
    save_ssh(
        home,
        {
            "label": "pod",
            "host": "pod.example",
            "username": "root",
            "private_key": "ssh-key",
            "pod_id": "pod1",
            "agents": ["runpod-expert"],
        },
    )
    seen = []

    def opener(request, timeout=30):
        del timeout
        url = request.full_url
        seen.append(url)
        if url.endswith("/action"):
            raise AssertionError("RunPod must not be started")
        if "/pods/" in url:
            return _Reply({"id": "pod1", "status": "RUNNING", "costPerHr": "0.24"})
        if url.endswith("/system_stats"):
            return _Reply({"ok": True})
        if url.endswith("/chat/completions"):
            body = json.loads(request.data.decode())
            assert body["model"] == "qwen-obliterated"
            assert body["messages"][0]["content"] == "hello from obliterated"
            return _Reply({"choices": [{"message": {"content": "runpod says hi"}}]})
        raise AssertionError(url)

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=home,
        urlopen=opener,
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
        assert body["running"] is True
        assert body["models"]["obliterated"]["configured"] is True
        assert body["models"]["obliterated"]["id"] == "qwen-obliterated"
        assert body["models"]["advanced"]["configured"] is False
        status, body = call("/api/chat", {"agent": "general", "message": "hello from obliterated", "model": "qwen-obliterated"})
        assert status == 200
        assert body["reply"] == "runpod says hi"
        assert any(url.endswith("/chat/completions") for url in seen)
        assert all("/action" not in url for url in seen)
    finally:
        server.shutdown()
