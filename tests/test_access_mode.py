"""Supervised and full access are Hermes approvals.mode, not a second policy."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from hermes_swarm.access_mode import AccessModeError, auto_approval_choice, read_access, write_access
from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog


def test_supervised_and_full_access_edit_only_the_approvals_block(tmp_path: Path):
    home = tmp_path / "home"
    config = home / "profiles" / "automation" / "config.yaml"
    config.parent.mkdir(parents=True)
    original = "memory:\n  memory_enabled: true\n\n# keep\nmcp_servers: {}\n"
    config.write_text(original, encoding="utf-8")
    assert read_access(home, "automation")["mode"] == "supervised"
    assert read_access(home, "automation")["hermes_mode"] == "smart"
    saved = write_access(home, "automation", "supervised", True)
    text = config.read_text(encoding="utf-8")
    assert saved["hermes_mode"] == "manual"
    assert "mode: manual" in text
    assert "confirm_sends: true" in text
    assert "# keep" in text
    assert "mcp_servers: {}" in text
    assert "memory_enabled: true" in text
    write_access(home, "automation", "full", False)
    text = config.read_text(encoding="utf-8")
    assert "mode: off" in text
    assert "confirm_sends: false" in text
    assert read_access(home, "automation")["mode"] == "full"
    assert read_access(home, "automation")["confirm_sends"] is False


def test_full_access_auto_approves_except_confirmed_sends(tmp_path: Path):
    home = tmp_path / "home"
    config = home / "profiles" / "automation" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("approvals:\n  mode: manual\n  confirm_sends: true\n", encoding="utf-8")
    assert auto_approval_choice(home, "automation", "execute_code", "ls") is None
    write_access(home, "automation", "full", True)
    assert auto_approval_choice(home, "automation", "execute_code", "ls") == "once"
    assert auto_approval_choice(home, "automation", "delegate_task", "child") == "once"
    assert auto_approval_choice(home, "automation", "gmail_send", "send the note") is None
    assert auto_approval_choice(home, "automation", "gmail_trash", "trash it") is None
    write_access(home, "automation", "full", False)
    assert auto_approval_choice(home, "automation", "gmail_send", "send the note") == "once"


def test_captain_access_is_unchanged(tmp_path: Path):
    home = tmp_path / "home"
    config = home / "profiles" / "captain-first-mate" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("marker: captain\napprovals:\n  mode: manual\n", encoding="utf-8")
    before = config.read_bytes()
    assert read_access(home, "captain-first-mate")["available"] is False
    try:
        write_access(home, "captain-first-mate", "full", False)
        raise AssertionError("captain access changed")
    except AccessModeError as exc:
        assert "not available" in str(exc)
    assert config.read_bytes() == before


def _http(port: int, method: str, path: str, body: bytes = b"", headers: dict | None = None):
    from http.client import HTTPConnection

    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    payload = response.read()
    found = {key.lower(): value for key, value in response.getheaders()}
    conn.close()
    return response.status, payload, found


def test_access_route_saves_the_profile_and_refuses_captain(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    captain = home / "profiles" / "captain-first-mate"
    captain.mkdir(parents=True)
    (captain / "config.yaml").write_text("marker: captain\n", encoding="utf-8")
    before = (captain / "config.yaml").read_bytes()
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        Catalog(tmp_path / "connections.json"),
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
        secret_values=lambda _name: "",
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        status, _body, headers = _http(
            port,
            "POST",
            "/api/login",
            json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            {"Content-Type": "application/json"},
        )
        assert status == 200
        cookie = headers["set-cookie"].split(";", 1)[0]
        status, body, _headers = _http(
            port,
            "POST",
            "/api/access",
            json.dumps({"agent": "general", "mode": "full", "confirm_sends": True}).encode(),
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        assert status == 200
        saved = json.loads(body.decode())
        assert saved["mode"] == "full"
        assert saved["hermes_mode"] == "off"
        assert saved["confirm_sends"] is True
        text = (home / "config.yaml").read_text(encoding="utf-8")
        assert "mode: off" in text
        assert "memory_enabled: true" in text
        status, body, _headers = _http(
            port,
            "POST",
            "/api/access",
            json.dumps({"agent": "captain-first-mate", "mode": "full", "confirm_sends": False}).encode(),
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        assert status == 400
        assert b"not available" in body
        assert (captain / "config.yaml").read_bytes() == before
    finally:
        server.shutdown()
