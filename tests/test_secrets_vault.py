"""HERDZ secrets vault: atomic storage, hot-reload, and write-only APIs."""

from __future__ import annotations

import json
import os
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.paid_media import read_token
from hermes_swarm.secrets_vault import delete_secret, list_secrets, load_vault, save_secret, vault_path


SECRET = "super-secret-token-a1b2"


def test_vault_atomic_permissions_and_hot_reload(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.delenv("META_ACCESS_TOKEN", raising=False)
    saved = save_secret("META_ACCESS_TOKEN", SECRET, home)
    path = vault_path(home)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert os.environ["META_ACCESS_TOKEN"] == SECRET
    assert read_token("META_ACCESS_TOKEN", home) == SECRET
    assert saved["configured"] is True
    assert saved["source"] == "vault"
    assert saved["masked_tail"] == "••••a1b2"
    assert SECRET not in json.dumps(saved)
    listed = list_secrets(home)
    blob = json.dumps(listed)
    assert SECRET not in blob
    row = next(item for item in listed["secrets"] if item["name"] == "META_ACCESS_TOKEN")
    assert row["masked_tail"] == "••••a1b2"
    delete_secret("META_ACCESS_TOKEN", home)
    assert "META_ACCESS_TOKEN" not in load_vault(home)
    assert os.environ.get("META_ACCESS_TOKEN") in {None, ""}


def test_short_secret_mask(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    row = save_secret("GITHUB_PAT", "short", home)
    assert row["masked_tail"] == "••••"
    assert "short" not in json.dumps(row)


def test_secrets_api_never_returns_plaintext(tmp_path: Path):
    home = tmp_path / "hermes"
    (home / "profiles").mkdir(parents=True)
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(path: str, payload: dict | None = None, cookie: str = "", method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read().decode(), response.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(), ""

    try:
        status, _body, cookie = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
        assert status == 200
        token = cookie.split(";", 1)[0]
        status, body, _cookie = call("/api/secrets", {"name": "META_ACCESS_TOKEN", "value": SECRET}, token, "POST")
        assert status == 200
        assert SECRET not in body
        payload = json.loads(body)
        assert payload["saved"]["masked_tail"] == "••••a1b2"
        assert read_token("META_ACCESS_TOKEN", home) == SECRET
        status, body, _cookie = call("/api/secrets", cookie=token)
        assert status == 200
        assert SECRET not in body
        listed = json.loads(body)
        names = {row["name"] for row in listed["secrets"]}
        assert "META_ACCESS_TOKEN" in names
        assert "RUNPOD_API_KEY" in names
        status, body, _cookie = call("/api/secrets/META_ACCESS_TOKEN", cookie=token, method="DELETE")
        assert status == 200
        assert SECRET not in body
        status, page, _cookie = call("/")
        assert "Secrets Vault" in page
        assert "Manage Secrets" in page
    finally:
        server.shutdown()
