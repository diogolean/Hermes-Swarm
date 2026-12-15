"""Gmail evidence files stay inside the artifacts folder and behind panel login."""

from __future__ import annotations

import json
import stat
import subprocess
import threading
import zipfile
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
    assert body["truncated"] is False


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
    meta = json.loads((html_path.parent / "m1.html.meta.json").read_text(encoding="utf-8"))
    assert meta["message_id"] == "m1"
    assert meta["from"] == "Ada"
    assert meta["subject"] == "Proof"
    assert meta["date"] == "Mon"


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


def _cdp_chrome(path: Path) -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import base64, json, os, struct, sys, zlib\n"
        "from pathlib import Path\n"
        "def chunk(tag, data):\n"
        "    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)\n"
        "raw = b'\\x00' + b'\\x00\\x00\\x00\\xff'\n"
        "ihdr = struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0)\n"
        "png_bytes = b'\\x89PNG\\r\\n\\x1a\\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')\n"
        "png = base64.b64encode(png_bytes).decode()\n"
        "pdf = base64.b64encode(b'%PDF-1.4\\n').decode()\n"
        "log = None\n"
        "for arg in sys.argv[1:]:\n"
        "    if arg.startswith('--screenshot='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(png_bytes)\n"
        "    if arg.startswith('--print-to-pdf='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'%PDF-1.4\\n')\n"
        "    if arg.startswith('--user-data-dir='):\n"
        "        (Path(sys.argv[0]).resolve().parent / 'user-data.txt').write_text(arg.split('=', 1)[1], encoding='utf-8')\n"
        "root = Path(sys.argv[0]).resolve().parent\n"
        "log = root / 'seen.json'\n"
        "if '--remote-debugging-pipe' not in sys.argv:\n"
        "    raise SystemExit(0)\n"
        "try:\n"
        "    os.fstat(3)\n"
        "    os.fstat(4)\n"
        "except OSError:\n"
        "    sys.stderr.write('Remote debugging pipe file descriptors are not open\\n')\n"
        "    raise SystemExit(13)\n"
        "(root / 'fds-open').write_text('3,4', encoding='utf-8')\n"
        "heights = [int(part) for part in os.environ.get('HERDZ_MEASURE', '624').split(',') if part]\n"
        "read = os.fdopen(3, 'rb', buffering=0)\n"
        "write = os.fdopen(4, 'wb', buffering=0)\n"
        "seen = []\n"
        "def read_msg():\n"
        "    buf = b''\n"
        "    while True:\n"
        "        ch = read.read(1)\n"
        "        if not ch:\n"
        "            return None\n"
        "        if ch == b'\\0':\n"
        "            break\n"
        "        buf += ch\n"
        "    return json.loads(buf) if buf else None\n"
        "def send(obj):\n"
        "    write.write(json.dumps(obj).encode() + b'\\0')\n"
        "    write.flush()\n"
        "while True:\n"
        "    msg = read_msg()\n"
        "    if msg is None:\n"
        "        break\n"
        "    seen.append(msg)\n"
        "    if log:\n"
        "        log.write_text(json.dumps(seen))\n"
        "    method = msg.get('method')\n"
        "    mid = msg.get('id')\n"
        "    session = msg.get('sessionId')\n"
        "    if method == 'Target.getTargets':\n"
        "        send({'id': mid, 'result': {'targetInfos': [{'targetId': 't1', 'type': 'page'}]}})\n"
        "    elif method == 'Target.attachToTarget':\n"
        "        send({'id': mid, 'result': {'sessionId': 's1'}})\n"
        "    elif method == 'Page.navigate':\n"
        "        send({'id': mid, 'result': {'frameId': 'f1'}})\n"
        "        send({'method': 'Page.loadEventFired', 'sessionId': session, 'params': {}})\n"
        "    elif method == 'Runtime.evaluate':\n"
        "        expr = (msg.get('params') or {}).get('expression') or ''\n"
        "        if 'scrollHeight' in expr:\n"
        "            value = heights.pop(0) if len(heights) > 1 else (heights[0] if heights else 624)\n"
        "            send({'id': mid, 'result': {'result': {'type': 'number', 'value': value}}})\n"
        "        elif 'responseStatus' in expr:\n"
        "            send({'id': mid, 'result': {'result': {'type': 'number', 'value': int(os.environ.get('HERDZ_HTTP', '200'))}}})\n"
        "        else:\n"
        "            send({'id': mid, 'result': {'result': {'type': 'boolean', 'value': True}}})\n"
        "    elif method == 'Page.captureScreenshot':\n"
        "        if os.environ.get('HERDZ_SHOT_FAIL') == '1':\n"
        "            send({'id': mid, 'error': {'code': -32000, 'message': 'Unable to capture screenshot'}})\n"
        "        else:\n"
        "            send({'id': mid, 'result': {'data': png}})\n"
        "    elif method == 'Page.printToPDF':\n"
        "        send({'id': mid, 'result': {'data': pdf}})\n"
        "    elif method == 'Browser.close':\n"
        "        send({'id': mid, 'result': {}})\n"
        "        break\n"
        "    elif mid is not None:\n"
        "        send({'id': mid, 'result': {}})\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_search_pages_past_two_hundred_and_flags_a_short_read(tmp_path: Path):
    from urllib.parse import parse_qs, urlparse

    def opener(request, timeout=20):
        del timeout
        url = request.full_url
        if "format=metadata" in url:
            raise AssertionError(url)
        if "/messages?" not in url:
            raise AssertionError(url)
        query = parse_qs(urlparse(url).query)
        token = (query.get("pageToken") or [""])[0]
        count = int((query.get("maxResults") or ["100"])[0])
        start = {"p2": 100, "p3": 200}.get(token, 0)
        if token == "stop":
            messages = [{"id": f"m{start + n}", "threadId": "t"} for n in range(count)]
            return _Response(json.dumps({"messages": messages, "nextPageToken": "stop", "resultSizeEstimate": 201}).encode())
        if start >= 200:
            messages = [{"id": f"m{200 + n}", "threadId": "t"} for n in range(50)]
            return _Response(json.dumps({"messages": messages, "resultSizeEstimate": 201}).encode())
        nxt = "p3" if start == 100 else "p2"
        messages = [{"id": f"m{start + n}", "threadId": "t"} for n in range(count)]
        return _Response(json.dumps({"messages": messages, "nextPageToken": nxt, "resultSizeEstimate": 201}).encode())

    tools = _tools(tmp_path, opener)
    full = json.loads(tools.call("automation", "gmail_search", {"query": "after:2019/08/01 before:2019/08/03"})["content"][0]["text"])
    assert len(full["messages"]) == 250
    assert full["truncated"] is False
    assert full["resultSizeEstimate"] == 201
    short = json.loads(tools.call("automation", "gmail_search", {"query": "in:inbox", "limit": 150})["content"][0]["text"])
    assert len(short["messages"]) == 150
    assert short["truncated"] is True


def test_bundle_groups_read_sidecars_and_mark_missing_items(tmp_path: Path, monkeypatch):
    from hermes_swarm.artifacts import bundle_run, write_bytes, write_meta

    home = tmp_path / "home"

    def render(html_path, pdf_path, png_path, **kwargs):
        del png_path, kwargs
        text = html_path.read_text(encoding="utf-8")
        assert "<h2>" in text and "<table>" in text and "<th>Subject</th>" in text
        assert "NOT FOUND" in text
        assert "Corte sistema" in text
        assert "nearby" not in text
        assert "# Artifacts" not in text and "| File |" not in text
        pdf_path.write_bytes(b"%PDF-1.4\n")

    monkeypatch.setattr("hermes_swarm.chromium_render.render_documents", render)
    write_bytes(home, "automation", "run1", "corte.pdf", b"%PDF")
    write_meta(
        home,
        "automation",
        "run1",
        "corte.pdf",
        {
            "message_id": "m9",
            "thread_id": "t9",
            "from": "Ada",
            "to": "Bea",
            "date": "02 Aug 2019",
            "subject": "Corte sistema",
            "attachment_filename": "corte.pdf",
            "source_url": "",
        },
    )
    write_bytes(home, "automation", "run1", "nearby.txt", b"related")
    saved = bundle_run(
        home,
        "automation",
        "run1",
        None,
        [
            {"name": "01-corte-sistema-02-08-2019", "note": "proves the cutoff", "files": ["corte.pdf"]},
            {"name": "02-missing-notice", "note": "the notice was requested", "files": []},
        ],
    )
    folder = home / "artifacts" / "automation" / "run1"
    index = (folder / "index.md").read_text(encoding="utf-8")
    assert "m9" in index
    assert "02 Aug 2019" in index
    assert "Ada" in index
    assert "NOT FOUND" in index
    assert "proves the cutoff" in index
    assert "nearby.txt" not in index
    csv_text = (folder / "index.csv").read_text(encoding="utf-8")
    assert "Corte sistema" in csv_text
    assert "NOT FOUND" in csv_text
    assert (folder / "index.pdf").read_bytes().startswith(b"%PDF")
    with zipfile.ZipFile(folder / "bundle.zip") as zipped:
        names = set(zipped.namelist())
    assert "01-corte-sistema-02-08-2019/corte.pdf" in names
    assert "index.pdf" in names
    assert "nearby.txt" not in names
    assert saved["missing"] == "02-missing-notice"


def test_capture_uses_the_measured_document_height(tmp_path: Path, monkeypatch):
    from hermes_swarm.chromium_render import fit_capture_height, render_url
    import hermes_swarm.chromium_render as render_mod

    assert fit_capture_height(624) == 624
    assert fit_capture_height(12000) == 8000
    assert fit_capture_height(0) == 800
    binary = tmp_path / "chrome"
    _cdp_chrome(binary)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    panel = []
    real_run = render_mod.subprocess.run

    def wrapped(argv, **kwargs):
        panel.append((list(argv), kwargs.get("pass_fds")))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(render_mod.subprocess, "run", wrapped)
    png = tmp_path / "shot.png"
    pdf = tmp_path / "shot.pdf"
    render_url("https://example.com/pricing", png, pdf, home=tmp_path)
    assert png.read_bytes().startswith(b"\x89PNG")
    assert pdf.read_bytes().startswith(b"%PDF")
    assert (png.parent / "fds-open").read_text(encoding="utf-8") == "3,4"
    assert not (png.parent / ".chrome-pipe").exists()
    seen = json.loads((png.parent / "seen.json").read_text(encoding="utf-8"))
    shot = next(item["params"] for item in seen if item.get("method") == "Page.captureScreenshot")
    assert "clip" not in shot
    assert "captureBeyondViewport" not in shot
    assert shot.get("format") == "png"
    heights = [item["params"]["height"] for item in seen if item.get("method") == "Emulation.setDeviceMetricsOverride"]
    assert heights == [1200]
    printed = next(item["params"] for item in seen if item.get("method") == "Page.printToPDF")
    assert printed["displayHeaderFooter"] is False
    expr = next(item["params"]["expression"] for item in seen if item.get("method") == "Runtime.evaluate" and "scrollHeight" in item["params"]["expression"])
    assert "documentElement" in expr and "scrollHeight" in expr and "body" in expr
    assert "getBoundingClientRect" in expr and "marginBottom" in expr and "offsetHeight" in expr
    assert panel and panel[0][1] in (None, ())
    assert "--remote-debugging-pipe" not in panel[0][0]
    assert "herdz-chrome-capture" in " ".join(panel[0][0])
    profile = (png.parent / "user-data.txt").read_text(encoding="utf-8")
    assert profile.startswith("/tmp/herdz-chrome-")
    assert not Path(profile).exists()
    meta = json.loads((png.parent / (png.name + ".meta.json")).read_text(encoding="utf-8"))
    assert meta["source_url"] == "https://example.com/pricing"


def test_capture_pads_and_remeasures_after_the_viewport(tmp_path: Path, monkeypatch):
    from hermes_swarm.chromium_render import chrome_argv, install_capture_helper, render_url

    binary = tmp_path / "chrome"
    _cdp_chrome(binary)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    monkeypatch.setenv("HERDZ_MEASURE", "770,782")
    png = tmp_path / "page.png"
    render_url("https://example.com/", png, None, home=tmp_path)
    seen = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
    steps = []
    for item in seen:
        method = item.get("method")
        if method == "Runtime.evaluate" and "scrollHeight" in item["params"]["expression"]:
            steps.append("measure")
        elif method == "Runtime.evaluate" and "responseStatus" in item["params"]["expression"]:
            steps.append("status")
        elif method == "Runtime.evaluate":
            steps.append("frame")
        elif method == "Emulation.setDeviceMetricsOverride":
            steps.append(item["params"]["height"])
        elif method == "Page.captureScreenshot":
            steps.append("shot")
    assert steps[0] == "status"
    assert 1200 in steps
    assert 786 not in steps and 798 not in steps
    assert steps[-1] == "shot"
    shot = next(item["params"] for item in seen if item.get("method") == "Page.captureScreenshot")
    assert "clip" not in shot
    assert "captureBeyondViewport" not in shot
    assert not (tmp_path / ".chrome-pipe").exists()
    profile = (tmp_path / "user-data.txt").read_text(encoding="utf-8")
    assert profile.startswith("/tmp/herdz-chrome-")
    assert not Path(profile).exists()
    owned = []
    monkeypatch.setattr("hermes_swarm.chromium_render.os.chown", lambda path, uid, gid: owned.append(Path(path)))
    (tmp_path / "bin" / "herdz-chrome-capture").unlink()
    helper = install_capture_helper(tmp_path)
    assert helper.parent.name == "bin"
    assert owned == [helper]
    stamp = helper.stat().st_mtime_ns
    owned.clear()
    again = install_capture_helper(tmp_path)
    assert again == helper
    assert helper.stat().st_mtime_ns == stamp
    assert owned == []
    pdf_argv = chrome_argv(str(binary), html="index.html", pdf="index.pdf")
    assert "--no-pdf-header-footer" in pdf_argv


def test_tall_pages_are_tiled_and_errors_are_not_silent(tmp_path: Path, monkeypatch):
    import importlib.util
    import struct

    script = Path(__file__).resolve().parents[1] / "scripts" / "herdz-chrome-capture.py"
    spec = importlib.util.spec_from_file_location("herdz_chrome_capture", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.capture_limit(782) == (798, False)
    assert module.capture_limit(25000) == (20000, True)
    assert module.scroll_plan(2500, 1200) == [(0, 1200, "top"), (1200, 1200, "top"), (2400, 100, "bottom")]
    assert module.scroll_plan(640, 1200) == [(0, 640, "top")]
    assert module.scroll_plan(9016, 1200)[-1] == (8400, 616, "bottom")
    sample = _png(4)
    joined = module.stitch_pngs([_png(1), _png(1)])
    assert struct.unpack(">I", joined[16:20])[0] == 1
    assert struct.unpack(">I", joined[20:24])[0] == 2
    bottom = module.crop_png(sample, 1, align="bottom")
    top = module.crop_png(sample, 2, align="top")
    assert struct.unpack(">I", bottom[20:24])[0] == 1
    assert struct.unpack(">I", top[20:24])[0] == 2
    assert module._decode_png(bottom)[4][0][0] == 4
    assert module._decode_png(top)[4][0][0] == 1
    assert module._decode_png(top)[4][1][0] == 2

    from hermes_swarm.chromium_render import render_url

    binary = tmp_path / "chrome"
    _cdp_chrome(binary)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    monkeypatch.setenv("HERDZ_MEASURE", "9000")
    png = tmp_path / "tall.png"
    info = render_url("https://example.com/wiki/Franchising", png, None, home=tmp_path)
    seen = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
    shots = [item["params"] for item in seen if item.get("method") == "Page.captureScreenshot"]
    scrolls = [int(item["params"]["expression"].split(",")[1].rstrip(")")) for item in seen if item.get("method") == "Runtime.evaluate" and "scrollTo" in item["params"].get("expression", "")]
    assert scrolls[0] == 0 and scrolls[1] == 1200 and scrolls[-1] == 8400
    assert all("clip" not in item and "captureBeyondViewport" not in item for item in shots)
    assert any("herdz-unfixed" in item["params"].get("expression", "") for item in seen if item.get("method") == "Runtime.evaluate")
    assert info["truncated"] is False
    assert info["height"] == 9000
    assert info["fallback"] is False
    assert struct.unpack(">I", png.read_bytes()[20:24])[0] == len(shots)
    monkeypatch.setenv("HERDZ_MEASURE", "25000")
    (tmp_path / "seen.json").unlink()
    long = tmp_path / "long.png"
    info = render_url("https://example.com/wiki/Franchising", long, None, home=tmp_path)
    assert info["truncated"] is True
    assert info["height"] == 25000
    assert info["captured"] == 20000
    seen = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
    scrolls = [int(item["params"]["expression"].split(",")[1].rstrip(")")) for item in seen if item.get("method") == "Runtime.evaluate" and "scrollTo" in item["params"].get("expression", "")]
    assert scrolls[-1] == 19200
    assert len(scrolls) == 17
    monkeypatch.setenv("HERDZ_MEASURE", "624")
    monkeypatch.setenv("HERDZ_HTTP", "429")
    warned = render_url("https://example.com/wiki/Franchising", tmp_path / "denied.png", None, home=tmp_path)
    assert warned["status"] == 429
    assert warned["warning"] == "HTTP 429"
    assert warned["fallback"] is False


def _png(height: int) -> bytes:
    import struct
    import zlib

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(bytes((0, index, 0, 0, 255)) for index in range(1, height + 1))
    ihdr = struct.pack(">IIBBBBB", 1, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_screenshot_command_does_not_use_host_pipe_fds(tmp_path: Path, monkeypatch):
    from hermes_swarm.chromium_render import FALLBACK_WINDOW, render_url

    binary = tmp_path / "chrome"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if '--remote-debugging-pipe' in sys.argv:\n"
        "    sys.stderr.write('Remote debugging pipe file descriptors are not open\\n')\n"
        "    raise SystemExit(13)\n"
        "for arg in sys.argv[1:]:\n"
        "    if arg.startswith('--screenshot='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'\\x89PNG\\r\\n')\n"
        "    if arg.startswith('--print-to-pdf='):\n"
        "        Path(arg.split('=', 1)[1]).write_bytes(b'%PDF-1.4\\n')\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("HERMES_BROWSER_EXECUTABLE", str(binary))
    calls = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("pass_fds")))
        assert kwargs.get("pass_fds") in (None, ())
        assert "--remote-debugging-pipe" not in argv
        return real_run(argv, **kwargs)

    monkeypatch.setattr("hermes_swarm.chromium_render.subprocess.run", run)
    png = tmp_path / "shot.png"
    calls_result = render_url("https://example.com/pricing", png, None, home=tmp_path)
    assert png.read_bytes().startswith(b"\x89PNG")
    assert calls_result["fallback"] is True
    assert "1600" in calls_result["warning"]
    assert "chromium pipe closed" in calls_result["warning"]
    assert "herdz-chrome-capture" in " ".join(calls[0][0])
    fallback = " ".join(calls[-1][0])
    assert "--screenshot=" in fallback
    assert f"--window-size=1280,{FALLBACK_WINDOW}" in fallback
    assert "12000" not in fallback
    assert "--remote-debugging-pipe" not in fallback
    monkeypatch.delenv("HERMES_BROWSER_EXECUTABLE", raising=False)
    monkeypatch.setattr("hermes_swarm.chromium_render.host_chromium", lambda: "")
    docker_calls = []

    def docker_run(argv, **kwargs):
        docker_calls.append((list(argv), kwargs.get("pass_fds")))
        assert kwargs.get("pass_fds") in (None, ())
        assert "--remote-debugging-pipe" not in argv
        if any("herdz-chrome-capture" in str(part) for part in argv):
            return subprocess.CompletedProcess(argv, 1, b'{"ok": false, "error": "Unable to capture screenshot (-32000)"}\n', b"")
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, b"/tmp/herdz-chrome-mktemp1", b"")
        for arg in argv:
            if arg.startswith("--screenshot="):
                png.write_bytes(b"\x89PNG\r\n")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr("hermes_swarm.chromium_render.subprocess.run", docker_run)
    render_url("https://example.com/pricing", png, None, home=tmp_path)
    assert docker_calls[0][0][:4] == ["docker", "exec", "-u", "10000"]
    assert "python3" in docker_calls[0][0]
    assert "/opt/data/bin/herdz-chrome-capture" in docker_calls[0][0]
    assert "--remote-debugging-pipe" not in docker_calls[0][0]
    shot = next(item[0] for item in docker_calls if any(part.startswith("--screenshot=") for part in item[0]))
    joined = " ".join(shot)
    assert f"--window-size=1280,{FALLBACK_WINDOW}" in joined
    assert "--user-data-dir=/tmp/herdz-chrome-mktemp1" in joined
    assert "/tmp/herdz-chrome-shot" not in joined
    assert "12000" not in joined
    assert any(part == "rm" and "/tmp/herdz-chrome-mktemp1" in item[0] for item in docker_calls for part in item[0])
    warned = render_url("https://example.com/pricing", png, None, home=tmp_path)
    assert "Unable to capture screenshot (-32000)" in warned["warning"]
    assert warned["fallback"] is True


def test_web_screenshot_saves_a_public_page(tmp_path: Path, monkeypatch):
    import socket
    from hermes_swarm.chromium_render import RenderError, public_http_url

    binary = tmp_path / "chrome"
    _cdp_chrome(binary)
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
    metas = list((tmp_path / "home" / "artifacts" / "automation" / "run1").glob("*.png.meta.json"))
    assert metas and json.loads(metas[0].read_text(encoding="utf-8"))["source_url"] == "https://example.com/pricing"
    blocked = json.loads(tools.call("automation", "web_screenshot", {"url": "http://10.1.1.1/", "run_id": "run1"})["content"][0]["text"])
    assert "not allowed" in blocked["error"]
    try:
        public_http_url("file:///etc/passwd")
    except RenderError:
        pass
    else:
        raise AssertionError("file url")


def test_attachment_download_writes_a_sidecar(tmp_path: Path):
    import base64

    def opener(request, timeout=20):
        del timeout
        if request.full_url.endswith("?format=full"):
            return _Response(
                json.dumps(
                    {
                        "threadId": "t1",
                        "payload": {
                            "mimeType": "multipart/mixed",
                            "headers": [
                                {"name": "From", "value": "Ada"},
                                {"name": "Subject", "value": "Proof"},
                                {"name": "Date", "value": "Mon"},
                            ],
                            "parts": [
                                {
                                    "filename": "note.txt",
                                    "mimeType": "text/plain",
                                    "body": {"attachmentId": "att1", "size": 2},
                                }
                            ],
                        },
                    }
                ).encode()
            )
        if "/attachments/att1" in request.full_url:
            return _Response(json.dumps({"data": base64.urlsafe_b64encode(b"hi").decode()}).encode())
        raise AssertionError(request.full_url)

    result = _tools(tmp_path, opener).call("automation", "gmail_attachments", {"id": "m1", "download": True, "run_id": "run1"})
    body = json.loads(result["content"][0]["text"])
    assert body["files"][0]["name"] == "note.txt"
    meta = json.loads((tmp_path / "home" / "artifacts" / "automation" / "run1" / "note.txt.meta.json").read_text(encoding="utf-8"))
    assert meta["message_id"] == "m1"
    assert meta["thread_id"] == "t1"
    assert meta["subject"] == "Proof"
    assert meta["attachment_filename"] == "note.txt"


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
