"""Nous catalog parsing, the connections toolset switch, and the MCP callback path."""

import json
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog
from hermes_swarm.nous_connectors import (
    begin_connect,
    connect_status,
    connector_argv,
    disconnect_app,
    parse_list,
    public_apps,
    read_portal_url,
    run_command,
    save_cache,
    set_grant,
)
from hermes_swarm.oauth_dcr import TokenStore


def test_connect_returns_the_url_before_the_process_exits():
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('https://portal.nousresearch.com/connect/abc', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        started = time.time()
        url = read_portal_url(proc, timeout=3)
        assert time.time() - started < 2
        assert url == "https://portal.nousresearch.com/connect/abc"
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_cache_is_readable_and_owned_for_hermes(tmp_path, monkeypatch):
    owned = {}

    monkeypatch.setattr("os.geteuid", lambda: 0)

    def fake_chown(path, uid, gid):
        owned["path"] = Path(path)
        owned["uid"] = uid
        owned["gid"] = gid

    monkeypatch.setattr("os.chown", fake_chown)
    save_cache(tmp_path, [{"id": "gmail", "title": "Gmail", "status": "disconnected"}])
    path = tmp_path / "swarm-bot" / "nous-connectors.json"
    assert path.stat().st_mode & 0o777 == 0o644
    assert owned["uid"] == 10000
    assert owned["gid"] == 10000
    assert owned["path"] == path


def test_panel_wires_the_connector_runner():
    home = Path("/tmp/herdz-nous-runner")
    home.mkdir(parents=True, exist_ok=True)
    directory = AgentDirectory(home / "agents.json", home / "sessions.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "")
    assert server.RequestHandlerClass.nous_runner is run_command


def test_parse_list_reads_not_connected_as_disconnected():
    text = "notion  not connected\ngmail  connected\nslack  auth required\ngoogledrive  Google Drive  not connected\n"
    rows = {item["id"]: item for item in parse_list(text)}
    assert rows["notion"] == {"id": "notion", "title": "notion", "status": "disconnected"}
    assert rows["gmail"]["status"] == "connected"
    assert rows["gmail"]["title"] == "gmail"
    assert rows["slack"]["status"] == "unknown"
    assert rows["slack"]["title"] == "auth required"
    assert rows["googledrive"]["title"] == "Google Drive"
    assert rows["googledrive"]["status"] == "disconnected"


def test_parse_list_reads_a_table_and_json_and_drops_captain():
    table = parse_list("slug name status\ngmail Gmail connected\ngoogledrive Google Drive disconnected\ncaptain-first-mate Captain connected\n")
    assert table[0] == {"id": "gmail", "title": "Gmail", "status": "connected"}
    assert table[1]["id"] == "googledrive"
    assert all(item["id"] != "captain-first-mate" for item in table)
    parsed = parse_list(json.dumps([{"slug": "notion", "name": "Notion", "status": "connected"}]))
    assert parsed == [{"id": "notion", "title": "Notion", "status": "connected"}]


def test_connect_command_is_headless_and_captures_the_url(tmp_path):
    argv = connector_argv("connect", "gmail")
    assert "-it" not in argv
    assert argv[1:4] == ["exec", "-u", "10000"]
    assert argv[-2:] == ["connect", "gmail"]
    seen = {}

    def runner(args):
        seen["args"] = args
        return "Open this URL:\nhttps://portal.nousresearch.com/connect/abc\nValid for 10 minutes.\n"

    started = begin_connect(tmp_path, "gmail", runner)
    assert started["url"] == "https://portal.nousresearch.com/connect/abc"
    assert started["expires_in"] == 600
    assert seen["args"][-1] == "gmail"


def test_poll_reports_connected_expired_and_disconnect(tmp_path):
    calls = {"n": 0}

    def runner(args):
        calls["n"] += 1
        if "list" in args:
            status = "connected" if calls["n"] > 1 else "disconnected"
            return f"gmail Gmail {status}\n"
        if "connect" in args:
            return "Open https://portal.nousresearch.com/connect/abc\n"
        return "ok\n"

    begin_connect(tmp_path, "gmail", runner)
    pending = connect_status(tmp_path, "gmail", runner)
    assert pending["status"] == "connected"
    save_cache(tmp_path, [{"id": "gmail", "title": "Gmail", "status": "connected"}])
    disconnect_app(tmp_path, "gmail", runner)
    cached = json.loads((tmp_path / "swarm-bot" / "nous-connectors.json").read_text(encoding="utf-8"))
    assert cached["apps"][0]["status"] == "disconnected"
    from hermes_swarm import nous_connectors

    nous_connectors._PENDING["slack"] = time.time() - 5
    expired = connect_status(tmp_path, "slack")
    assert expired["status"] == "expired"


def test_grant_toggles_the_connections_toolset_and_refuses_captain(tmp_path):
    profile = tmp_path / "profiles" / "research"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("agent:\n  disabled_toolsets:\n    - web\n", encoding="utf-8")
    set_grant(tmp_path, "gmail", "research", True)
    text = (profile / "config.yaml").read_text(encoding="utf-8")
    assert "connections" not in text
    assert "web" in text
    set_grant(tmp_path, "gmail", "research", False)
    text = (profile / "config.yaml").read_text(encoding="utf-8")
    assert "- connections" in text
    try:
        set_grant(tmp_path, "gmail", "captain-first-mate", True)
    except ValueError as exc:
        assert "captain" in str(exc)
    else:
        raise AssertionError("captain grant was accepted")
    assert not (tmp_path / "profiles" / "captain-first-mate").exists()
    view = public_apps(tmp_path, "research", [{"id": "gmail", "title": "Gmail", "status": "disconnected"}])
    assert view["scope"] == "toolset"
    assert "cannot hide one app" in view["limitation"]


def test_mcp_callback_stores_the_token_and_does_not_echo_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_SWARM_MCP_CALLBACK_BASE", "https://herdz.diogolean.com")
    monkeypatch.setenv("HERDZ_PROFILE_RUNNER", "skip")
    home = tmp_path / "home"
    home.mkdir()
    directory = AgentDirectory(home / "agents.json", home / "sessions.json")
    directory.hermes_home = home
    store = TokenStore(home / "tokens.bin")
    store.put(
        "dcr:state-1",
        {
            "verifier": "verifier",
            "connection": "notion",
            "client_id": "client",
            "token_endpoint": "https://mcp.notion.com/token",
            "resource": "https://mcp.notion.com/mcp",
            "redirect_uri": "https://herdz.diogolean.com/oauth/mcp/notion/callback",
        },
    )
    catalog = Catalog(home / "connections.json")
    catalog.add_preset("notion")

    def opener(request, timeout=20):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"access_token":"secret-token","token_type":"Bearer"}'

        return Response()

    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        catalog=catalog,
        hermes_home=home,
        token_store=home / "tokens.bin",
        urlopen=opener,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/oauth/mcp/notion/callback?" + urlencode({"code": "auth-code", "state": "state-1"}))
        response = connection.getresponse()
        body = response.read()
        location = response.getheader("Location") or ""
        assert response.status == 302
        assert location == "/?apps=1"
        assert "secret-token" not in location
        assert b"secret-token" not in body
        assert b"auth-code" not in body
        saved = TokenStore(home / "tokens.bin").get("account:notion") or {}
        assert saved.get("access_token") == "secret-token"
    finally:
        server.shutdown()
