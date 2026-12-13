"""Native Google and Telegram login stay free of secret values in replies."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from urllib.parse import unquote

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog
from hermes_swarm.google_connect import GOOGLE_REDIRECT, authorize_url, loopback_grant
from hermes_swarm.oauth_dcr import TokenStore, discover_oauth
from hermes_swarm.telegram_login import finish_telegram_login


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_google_authorize_url_keeps_the_client_secret_out():
    client_secret = "csecret"
    url = authorize_url("client-id", "gmail", "state-1", "challenge-1")
    assert GOOGLE_REDIRECT in unquote(url)
    assert "127.0.0.1:53682" in unquote(url)
    assert "tail4bd83a" not in url
    assert "gmail.readonly" in url
    assert "gmail.modify" in url
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert client_secret not in url
    calendar = authorize_url("client-id", "calendar", "state-1", "challenge-1")
    assert "calendar.events" in calendar
    drive = authorize_url("client-id", "drive", "state-1", "challenge-1")
    assert "drive.file" in drive


def test_telegram_login_reply_does_not_contain_the_session(tmp_path: Path):
    phrase = "session-value-not-shown"
    result = finish_telegram_login("12345", lambda code: phrase if code == "12345" else "", tmp_path / "telegram-user.session")
    encoded = json.dumps(result)
    assert encoded == '{"ok": true}'
    assert phrase not in encoded
    stored = (tmp_path / "telegram-user.session").read_text(encoding="utf-8").strip()
    assert stored == phrase
    assert oct((tmp_path / "telegram-user.session").stat().st_mode & 0o777) == "0o600"


def test_google_callback_stores_tokens_and_hides_them(tmp_path: Path):
    client_secret = "csecret"
    code = "authcode"
    refresh = "refresh-ok"
    store = TokenStore(tmp_path / "tokens.bin")
    store.put("google:state-1", {"verifier": "verifier-1", "connection": "gmail", "client_id": "client-id"})

    def opener(request, timeout=20):
        del timeout
        body = request.data.decode()
        assert "client_secret=" + client_secret in body
        assert "code=" + code in body
        payload = json.dumps({"access_token": "access-ok", "refresh_token": refresh}).encode()
        return _Response(200, payload)

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        token_store=tmp_path / "tokens.bin",
        secret_values=lambda name: client_secret if name == "GOOGLE_OAUTH_CLIENT_SECRET" else "",
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/oauth/google/callback?code={code}&state=state-1") as response:
            page = response.read().decode()
        assert "Google ligado" in page
        assert code not in page
        assert client_secret not in page
        assert refresh not in page
        saved = TokenStore(tmp_path / "tokens.bin").get("account:gmail") or {}
        assert saved.get("refresh_token") == refresh
        assert refresh.encode() not in (tmp_path / "tokens.bin").read_bytes()
    finally:
        server.shutdown()


def test_desktop_paste_accepts_only_the_loopback_redirect(tmp_path: Path):
    client_secret = "csecret"
    code = "authcode"
    with pytest.raises(Exception):
        loopback_grant("https://evil.example/oauth/google/callback?code=authcode&state=state-1")
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    TokenStore(tmp_path / "tokens.bin").put(
        "google:state-1",
        {"verifier": "verifier-1", "connection": "gmail", "client_id": "client-id"},
    )

    def opener(request, timeout=20):
        del timeout
        assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A53682" in request.data.decode()
        payload = json.dumps({"access_token": "access-ok", "refresh_token": "refresh-ok"}).encode()
        return _Response(200, payload)

    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        catalog,
        token_store=tmp_path / "tokens.bin",
        secret_values=lambda name: client_secret if name == "GOOGLE_OAUTH_CLIENT_SECRET" else "",
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(login) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        pasted = f"http://127.0.0.1:53682/oauth/google/callback?code={code}&state=state-1"
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/gmail/google",
            data=json.dumps({"redirect": pasted}).encode(),
            method="POST",
            headers={"Cookie": cookie, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:
            body = response.read().decode()
        assert body == '{"ok": true}'
        assert code not in body
    finally:
        server.shutdown()


def test_panel_setup_stores_google_and_telegram_without_echoing_them(tmp_path: Path):
    google_value = "dummy-client-secret"
    client_id = "dummy-client-id.apps.googleusercontent.com"
    telegram_value = "dummy-hash-value"
    phone_value = "+15550001111"
    home = tmp_path / "home"
    catalog = Catalog(tmp_path / "connections.json")
    server = make_server(
        "127.0.0.1",
        0,
        AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json"),
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        catalog,
        hermes_home=home,
        token_store=tmp_path / "tokens.bin",
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(login) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        headers = {"Cookie": cookie, "Content-Type": "application/json"}
        uploaded = json.dumps({"installed": {"client_id": client_id, "client_secret": google_value}})
        save = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/google-client",
            data=json.dumps({"client": uploaded}).encode(),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(save) as response:
            body = response.read().decode()
        assert body == '{"ok": true, "status": "cliente configurado"}'
        assert google_value not in body
        assert client_id not in body
        stored = home / "secrets" / "google-client.json"
        assert oct(stored.stat().st_mode & 0o777) == "0o600"
        assert google_value in stored.read_text(encoding="utf-8")
        web_client = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/google-client",
            data=json.dumps({"client": json.dumps({"web": {"client_id": "web-id", "client_secret": google_value}})}).encode(),
            method="POST",
            headers=headers,
        )
        try:
            urllib.request.urlopen(web_client)
            raise AssertionError("web client was accepted")
        except urllib.error.HTTPError as error:
            refused = error.read().decode()
        assert google_value not in refused
        add = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections",
            data=json.dumps({"preset": "gmail"}).encode(),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(add) as response:
            added = response.read().decode()
        assert google_value not in added
        connect = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/gmail/connect",
            data=json.dumps({"agent": "general"}).encode(),
            method="POST",
            headers=headers,
        )
        try:
            urllib.request.urlopen(connect)
            raise AssertionError("gmail connect used the desktop client")
        except urllib.error.HTTPError as error:
            refused = error.read().decode()
        assert google_value not in refused
        assert "127.0.0.1:53682" not in refused
        assert "panel Google sign-in client" in refused
        telegram = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connections/telegram-secrets",
            data=json.dumps({"api_id": "123456", "api_hash": telegram_value, "phone": phone_value}).encode(),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(telegram) as response:
            saved_body = response.read().decode()
        assert saved_body == '{"ok": true}'
        assert telegram_value not in saved_body
        assert phone_value not in saved_body
        secret_file = home / "secrets" / "telegram-user.env"
        assert oct(secret_file.stat().st_mode & 0o777) == "0o600"
        listing = urllib.request.Request(f"http://127.0.0.1:{port}/api/connections", headers={"Cookie": cookie})
        with urllib.request.urlopen(listing) as response:
            catalog_body = response.read().decode()
        assert "cliente configurado" in catalog_body
        assert '"telegram_secrets": "configured"' in catalog_body
        for hidden in (google_value, client_id, telegram_value, phone_value):
            assert hidden not in catalog_body
    finally:
        server.shutdown()


def test_missing_oauth_metadata_is_not_a_connection(tmp_path: Path):
    del tmp_path

    def opener(request, timeout=15):
        del request, timeout
        return _Response(404, b"")

    assert discover_oauth("https://mcp.notion.com/mcp", opener) is None
