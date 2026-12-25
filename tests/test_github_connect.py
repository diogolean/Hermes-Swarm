"""GitHub device flow, PAT fallback, git author, and token redaction."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog
from hermes_swarm.github_connect import (
    GitHubConnectError,
    disconnect,
    poll_device_flow,
    save_author,
    start_device_flow,
    status,
)
from hermes_swarm.redact import redact


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener(routes):
    def open_url(request, timeout=12):
        del timeout
        url = request.full_url if hasattr(request, "full_url") else str(request)
        for needle, payload in routes.items():
            if needle in url:
                if isinstance(payload, Exception):
                    raise payload
                return FakeResponse(payload)
        raise AssertionError(url)

    return open_url


def test_device_flow_start_returns_user_code_without_secrets(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    started = start_device_flow(
        home,
        opener=_opener(
            {
                "login/device/code": {
                    "device_code": "device-secret-code",
                    "user_code": "WDJB-MJHT",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 900,
                    "interval": 5,
                }
            }
        ),
    )
    blob = json.dumps(started)
    assert started["user_code"] == "WDJB-MJHT"
    assert started["verification_uri"] == "https://github.com/login/device"
    assert started["state"] == "pending"
    assert "device-secret-code" not in blob
    assert "device_code" not in blob
    stored = (home / "secrets" / "github-device.json").read_text(encoding="utf-8")
    assert "device-secret-code" in stored


def test_device_flow_poll_pending_then_connects(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(tmp_path / "captain-home"))
    monkeypatch.setattr("hermes_swarm.github_connect._sandbox_running", lambda runner=None: False)
    start_device_flow(
        home,
        opener=_opener(
            {
                "login/device/code": {
                    "device_code": "device-secret-code",
                    "user_code": "WDJB-MJHT",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 900,
                    "interval": 5,
                }
            }
        ),
    )
    pending = poll_device_flow(
        home,
        opener=_opener({"login/oauth/access_token": {"error": "authorization_pending"}}),
    )
    assert pending["state"] == "pending"
    assert pending["user_code"] == "WDJB-MJHT"
    connected = poll_device_flow(
        home,
        opener=_opener(
            {
                "login/oauth/access_token": {"access_token": "gho_testtokenvalue", "token_type": "bearer"},
                "/user/orgs": [{"login": "acme"}, {"login": "partner-labs"}],
                "/user/emails": [{"email": "diogo@example.com", "primary": True, "verified": True}],
                "/user": {"login": "diogolean", "name": "Diogo Lean", "email": None},
            }
        ),
    )
    blob = json.dumps(connected)
    assert connected["connected"] is True
    assert connected["login"] == "diogolean"
    assert connected["org_count"] == 2
    assert "acme" in connected["orgs"]
    assert connected["author_email"] == "diogo@example.com"
    assert "gho_testtokenvalue" not in blob
    token = (home / "secrets" / "github-oauth.token").read_text(encoding="utf-8")
    assert "gho_testtokenvalue" in token
    hosts = (tmp_path / "captain-home" / ".config" / "gh" / "hosts.yml").read_text(encoding="utf-8")
    assert "diogolean" in hosts


def test_status_parses_saved_account_and_pat_flag(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    (home / "swarm-bot").mkdir(parents=True)
    (home / "secrets").mkdir()
    (home / "swarm-bot" / "github-connect.json").write_text(
        json.dumps({"connected": True, "login": "diogolean", "orgs": ["acme"], "org_count": 1, "source": "device"}),
        encoding="utf-8",
    )
    (home / "secrets" / "github-oauth.token").write_text("gho_testtokenvalue\n", encoding="utf-8")
    monkeypatch.setattr("hermes_swarm.github_connect._sandbox_running", lambda runner=None: False)
    payload = status(home, pat="ghp_should_not_leak")
    blob = json.dumps(payload)
    assert payload["connected"] is True
    assert payload["login"] == "diogolean"
    assert payload["pat_available"] is True
    assert "ghp_should_not_leak" not in blob
    assert "gho_testtokenvalue" not in blob


def test_git_author_save_and_trailer(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain = tmp_path / "captain-home"
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain))
    monkeypatch.setattr("hermes_swarm.github_connect._sandbox_running", lambda runner=None: False)
    saved = save_author(
        home,
        {
            "author_name": "Diogo Lean",
            "author_email": "diogo@example.com",
            "trailer_enabled": True,
            "trailer": "Built with HERDZ",
        },
    )
    assert saved["author_name"] == "Diogo Lean"
    assert saved["author_email"] == "diogo@example.com"
    assert saved["trailer_enabled"] is True
    config = (captain / ".gitconfig").read_text(encoding="utf-8")
    assert "Diogo Lean" in config
    assert "diogo@example.com" in config


def test_disconnect_clears_public_login(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    (home / "secrets").mkdir(parents=True)
    (home / "swarm-bot").mkdir()
    (home / "secrets" / "github-oauth.token").write_text("gho_testtokenvalue\n", encoding="utf-8")
    (home / "swarm-bot" / "github-connect.json").write_text(json.dumps({"connected": True, "login": "diogolean"}), encoding="utf-8")
    monkeypatch.setattr("hermes_swarm.github_connect._sandbox_running", lambda runner=None: False)
    payload = disconnect(home)
    assert payload["connected"] is False
    assert payload["login"] == ""
    assert not (home / "secrets" / "github-oauth.token").exists()


def test_redact_github_oauth_and_pat_tokens():
    text = "oauth gho_abcdefghijk pat ghp_abcdefghijk fine github_pat_abcdefghijk"
    cleaned = redact(text)
    assert "gho_abcdefghijk" not in cleaned
    assert "ghp_abcdefghijk" not in cleaned
    assert "github_pat_abcdefghijk" not in cleaned
    assert cleaned.count("[redacted]") >= 3


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_github_device_flow_api_never_returns_token(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(tmp_path / "captain-home"))
    monkeypatch.setattr("hermes_swarm.github_connect._sandbox_running", lambda runner=None: False)
    monkeypatch.setattr(
        "hermes_swarm.github_connect._http_json",
        lambda url, payload, opener=None: {
            "device_code": "device-secret-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 900,
            "interval": 5,
        }
        if "device/code" in url
        else {"error": "authorization_pending"},
    )
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    catalog = Catalog(tmp_path / "connections.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", catalog, hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    cookie = _login(port)

    def call(path: str, payload: dict | None = None, method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        req.add_header("Cookie", cookie)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    code, body = call("/api/connections/github/device", {}, method="POST")
    assert code == 200
    assert body["user_code"] == "ABCD-EFGH"
    blob = json.dumps(body)
    assert "device-secret-code" not in blob
    assert "device_code" not in blob
    code, pending = call("/api/connections/github/device")
    assert code == 200
    assert pending["state"] == "pending"
    code, view = call("/api/connections")
    assert code == 200
    assert view["github"]["user_code"] == "ABCD-EFGH"
    assert "gho_" not in json.dumps(view)
    server.shutdown()


def test_github_author_requires_email(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    try:
        save_author(home, {"author_name": "Diogo", "author_email": "not-an-email"})
        raise AssertionError("expected GitHubConnectError")
    except GitHubConnectError:
        pass
