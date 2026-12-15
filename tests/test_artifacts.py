"""Gmail evidence files stay inside the artifacts folder and behind panel login."""

from __future__ import annotations

import json
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog
from hermes_swarm.gmail_connect import ACCOUNT_KEY
from hermes_swarm.gmail_mcp import GmailTools
from hermes_swarm.oauth_dcr import TokenStore

ACCESS = "access-ok"
CLIENT_ID = "herdz-web.apps.googleusercontent.com"
CLIENT_SECRET = "web-secret"


class _Response:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.status = 200

    def read(self, size=-1):
        del size
        body, self._payload = self._payload, b""
        return body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _tools(tmp_path: Path, opener):
    home = tmp_path / "home"
    home.mkdir()
    store = TokenStore(tmp_path / "tokens.bin")
    store.put(
        ACCOUNT_KEY,
        {
            "access_token": ACCESS,
            "refresh_token": "refresh-ok",
            "expires_at": 9_999_999_999,
            "refreshed_at": 1,
            "email": "owner@example.com",
            "needs_reconnect": False,
            "scope": "https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_preset("gmail")
    conn = catalog.connections["gmail"]
    conn.enabled = True
    conn.agents = ["automation"]
    catalog.save()
    return GmailTools(home, tmp_path / "tokens.bin", tmp_path / "connections.json", lambda: (CLIENT_ID, CLIENT_SECRET), opener)


def test_panel_markdown_renders_artifact_thumbnails():
    import subprocess

    script = r"""
const intake = require('./web/swarm-bot/intake.js');
const html = intake.decorateArtifacts('See /api/artifacts/file?agent=automation&amp;run=run1&amp;name=shot.png and /api/artifacts/file?agent=automation&amp;run=run1&amp;name=bundle.zip');
if (!html.includes('class="artifact-shot"') || !html.includes('class="artifact-file"')) process.exit(1);
if (!html.includes('shot.png') || !html.includes('bundle.zip')) process.exit(2);
"""
    completed = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1], check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def test_gmail_search_pages_and_returns_headers(tmp_path: Path):
    def opener(request, timeout=20):
        del timeout
        url = request.full_url
        if "pageToken=page-2" in url:
            return _Response(json.dumps({"messages": [{"id": "m2", "threadId": "t2"}], "resultSizeEstimate": 2}).encode())
        if "/messages?" in url:
            return _Response(
                json.dumps(
                    {
                        "messages": [{"id": "m1", "threadId": "t1"}],
                        "nextPageToken": "page-2",
                        "resultSizeEstimate": 2,
                    }
                ).encode()
            )
        if "format=metadata" in url and "/messages/m1" in url:
            return _Response(
                json.dumps({"payload": {"headers": [{"name": "From", "value": "Ada"}, {"name": "Subject", "value": "Hello"}, {"name": "Date", "value": "Mon, 1 Dec 2026"}]}}).encode()
            )
        if "format=metadata" in url and "/messages/m2" in url:
            return _Response(
                json.dumps({"payload": {"headers": [{"name": "From", "value": "Bea"}, {"name": "Subject", "value": "Next"}, {"name": "Date", "value": "Tue, 2 Dec 2026"}]}}).encode()
            )
        raise AssertionError(url)

    tools = _tools(tmp_path, opener)
    result = tools.call("automation", "gmail_search", {"query": "in:inbox", "limit": 100})
    body = json.loads(result["content"][0]["text"])
    assert [item["id"] for item in body["messages"]] == ["m1", "m2"]
    assert body["messages"][0]["from"] == "Ada"
    assert body["messages"][0]["subject"] == "Hello"
    assert body["messages"][1]["date"].startswith("Tue")


def test_gmail_export_uses_the_given_chromium(tmp_path: Path, monkeypatch):
    binary = tmp_path / "chrome"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "for arg in sys.argv[1:]:\n"
        "    if arg.startswith('--print-to-pdf='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'%PDF-1.4\\n')\n"
        "    if arg.startswith('--screenshot='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'\\x89PNG\\r\\n')\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    html = "<p>Hello <b>there</b></p>"
    encoded = __import__("base64").urlsafe_b64encode(html.encode()).decode().rstrip("=")

    def opener(request, timeout=20):
        del timeout
        if request.full_url.endswith("?format=full"):
            return _Response(
                json.dumps(
                    {
                        "payload": {
                            "mimeType": "text/html",
                            "headers": [
                                {"name": "From", "value": "Ada"},
                                {"name": "To", "value": "Bea"},
                                {"name": "Date", "value": "Mon"},
                                {"name": "Subject", "value": "Proof"},
                                {"name": "Message-ID", "value": "<abc@example.com>"},
                            ],
                            "body": {"data": encoded},
                        }
                    }
                ).encode()
            )
        raise AssertionError(request.full_url)

    tools = _tools(tmp_path, opener)
    result = tools.call("automation", "gmail_export", {"id": "m1", "run_id": "run1"})
    body = json.loads(result["content"][0]["text"])
    names = {item["name"] for item in body["files"]}
    assert {"m1.html", "m1.pdf", "m1.png"} <= names
    html_path = tmp_path / "home" / "artifacts" / "automation" / "run1" / "m1.html"
    text = html_path.read_text(encoding="utf-8")
    assert "From: Ada" in text
    assert "Message-ID: &lt;abc@example.com&gt;" in text
    assert "Hello" in text
    assert "remote-debugging" not in text


def test_artifact_route_requires_login_and_rejects_traversal(tmp_path: Path):
    home = tmp_path / "home"
    target = home / "artifacts" / "automation" / "run1"
    target.mkdir(parents=True)
    (target / "shot.png").write_bytes(b"\x89PNG\r\n")
    (home / "secrets").mkdir()
    (home / "secrets" / "note.txt").write_text("nope", encoding="utf-8")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def get(path: str, cookie: str = "") -> tuple[int, bytes]:
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
        if cookie:
            request.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    status, body = get("/api/artifacts/file?agent=automation&run=run1&name=shot.png")
    assert status == 401
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    status, body = get("/api/artifacts/file?agent=automation&run=run1&name=shot.png", cookie)
    assert status == 200
    assert body.startswith(b"\x89PNG")
    status, body = get("/api/artifacts/file?agent=automation&run=run1&name=..", cookie)
    assert status == 401
    assert b"not allowed" in body
    status, _body = get("/api/artifacts/file?agent=captain-first-mate&run=run1&name=shot.png", cookie)
    assert status == 401
    server.shutdown()
