"""Gmail evidence files stay inside the artifacts folder and behind panel login."""

from __future__ import annotations

import json
import stat
import subprocess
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


def test_private_urls_are_refused_and_docker_argv_is_a_list(monkeypatch):
    from hermes_swarm.chromium_render import docker_argv, page_height, public_http_url, RenderError
    import socket

    def fake(host, *_args, **_kwargs):
        mapping = {
            "example.com": "93.184.216.34",
            "localhost": "127.0.0.1",
            "printer.local": "192.168.1.9",
            "inside.internal": "10.0.0.4",
        }
        address = mapping.get(host, "10.9.9.9")
        return [(socket.AF_INET, 0, 0, "", (address, 0))]

    monkeypatch.setattr("hermes_swarm.chromium_render.socket.getaddrinfo", fake)
    assert public_http_url("https://example.com/a") == "https://example.com/a"
    for url in ("file:///etc/passwd", "http://127.0.0.1/", "http://localhost/x", "https://printer.local/", "http://10.1.2.3/", "http://192.168.0.5/", "http://inside.internal/"):
        try:
            public_http_url(url)
        except RenderError:
            continue
        raise AssertionError(url)
    argv = docker_argv("file:///opt/data/artifacts/automation/run1/m1.html", pdf="/opt/data/artifacts/automation/run1/m1.pdf", height=page_height(8000))
    assert argv[:4] == ["docker", "exec", "-u", "10000"]
    assert "/opt/hermes/tools/chromium-1254/chrome-linux-arm64/chrome" in argv
    assert any(part.startswith("--window-size=1280,") and int(part.split(",")[1]) > 1000 for part in argv)
    assert "file:///opt/data/artifacts/automation/run1/m1.html" in argv
    assert not any("From:" in part or "secret" in part for part in argv)


def test_artifact_files_are_owned_by_the_gateway_user(tmp_path, monkeypatch):
    from hermes_swarm.artifacts import write_bytes

    seen = []
    monkeypatch.setattr("hermes_swarm.artifacts.os.chown", lambda path, uid, gid: seen.append((uid, gid)))
    saved = write_bytes(tmp_path, "automation", "run1", "note.txt", b"hello")
    path = tmp_path / "artifacts" / "automation" / "run1" / "note.txt"
    assert path.read_bytes() == b"hello"
    assert saved["url"].endswith("name=note.txt")
    assert (10000, 10000) in seen
    assert path.stat().st_mode & 0o777 == 0o644


def test_memory_script_drops_only_the_stale_lines(tmp_path, capsys):
    import importlib.util

    path = tmp_path / "MEMORY.md"
    path.write_text(
        "Keep the operator preference for short replies.\n"
        "The Gmail MCP runs inside the gateway container.\n"
        "There is no browser navigate or screenshot toolset.\n"
        "keep-the-operator-note\n",
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "herdz_fix_automation_memory.py"
    spec = importlib.util.spec_from_file_location("herdz_fix_automation_memory", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main([str(path)]) == 0
    text = path.read_text(encoding="utf-8")
    assert "gateway container" not in text
    assert "screenshot toolset" not in text
    assert "short replies" in text
    assert "keep-the-operator-note" in text
    diff = capsys.readouterr().out
    assert "-The Gmail MCP" in diff or "-The Gmail MCP runs" in diff
    assert "screenshot toolset" in diff
    assert path.with_name("MEMORY.md.herdz-bak").is_file()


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


def test_gmail_export_uses_docker_exec_when_the_host_has_no_chromium(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HERMES_BROWSER_EXECUTABLE", raising=False)
    home = tmp_path / "home"
    seen = []

    def runner(argv, check=False, timeout=45, capture_output=True):
        del check, timeout, capture_output
        seen.append(list(argv))
        for arg in argv:
            if arg.startswith("--print-to-pdf=") or arg.startswith("--screenshot="):
                container = arg.split("=", 1)[1]
                target = home / container.removeprefix("/opt/data/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"%PDF-1.4\n" if "pdf" in arg else b"\x89PNG\r\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr("hermes_swarm.chromium_render.subprocess.run", runner)
    html = "<p>" + ("line<br>" * 400) + "</p>"
    encoded = __import__("base64").urlsafe_b64encode(html.encode()).decode().rstrip("=")

    def opener(request, timeout=20):
        del timeout
        if request.full_url.endswith("?format=full"):
            return _Response(
                json.dumps(
                    {
                        "payload": {
                            "mimeType": "text/html",
                            "headers": [{"name": "Subject", "value": "Proof of mail"}],
                            "body": {"data": encoded},
                        }
                    }
                ).encode()
            )
        raise AssertionError(request.full_url)

    result = _tools(tmp_path, opener).call("automation", "gmail_export", {"id": "m1", "run_id": "run1"})
    body = json.loads(result["content"][0]["text"])
    assert {"m1.html", "m1.pdf", "m1.png"} <= {item["name"] for item in body["files"]}
    assert seen and seen[0][:4] == ["docker", "exec", "-u", "10000"]
    joined = " ".join(seen[0])
    assert "hermes-swarm-gateway-1" in joined
    assert "file:///opt/data/artifacts/automation/run1/m1.html" in joined
    assert "Proof of mail" not in joined
    height = next(int(part.split(",")[1]) for part in seen[0] if part.startswith("--window-size="))
    assert height > 1000


def test_web_screenshot_saves_a_public_page(tmp_path: Path, monkeypatch):
    import socket
    from hermes_swarm.chromium_render import RenderError, public_http_url

    binary = tmp_path / "chrome"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "for arg in sys.argv[1:]:\n"
        "    if arg.startswith('--screenshot='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'\\x89PNG\\r\\n')\n"
        "    if arg.startswith('--print-to-pdf='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'%PDF-1.4\\n')\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    monkeypatch.setattr(
        "hermes_swarm.chromium_render.socket.getaddrinfo",
        lambda host, *_args, **_kwargs: [(socket.AF_INET, 0, 0, "", ("93.184.216.34" if host == "example.com" else "10.1.1.1", 0))],
    )
    tools = _tools(tmp_path, lambda *_args, **_kwargs: None)
    ok = json.loads(tools.call("automation", "web_screenshot", {"url": "https://example.com/pricing", "run_id": "run1", "pdf": True})["content"][0]["text"])
    names = {item["name"] for item in ok["files"]}
    assert any(name.endswith(".png") for name in names)
    assert any(name.endswith(".pdf") for name in names)
    blocked = json.loads(tools.call("automation", "web_screenshot", {"url": "http://10.1.1.1/", "run_id": "run1"})["content"][0]["text"])
    assert "not allowed" in blocked["error"]
    try:
        public_http_url("file:///etc/passwd")
    except RenderError:
        pass
    else:
        raise AssertionError("file url")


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
