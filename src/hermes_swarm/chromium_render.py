"""Render HTML with Chromium.

The panel process is on the host and has no browser. The gateway container
has Chrome for Testing and sees this tree at ``/opt/data``. A host binary in
``HERMES_BROWSER_EXECUTABLE`` is used when it exists. Commands are argv lists.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import select
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

CONTAINER = os.environ.get("HERMES_GATEWAY_CONTAINER", "hermes-swarm-gateway-1")
CONTAINER_CHROME = os.environ.get(
    "HERMES_CONTAINER_CHROME",
    "/opt/hermes/tools/chromium-1254/chrome-linux-arm64/chrome",
)
CONTAINER_USER = os.environ.get("HERMES_ARTIFACT_UID") or os.environ.get("HERMES_UID") or "10000"


class RenderError(RuntimeError):
    """Chromium did not produce the file."""


def public_http_url(url: str) -> str:
    """Allow only public http(s). file:// and private addresses are refused."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RenderError("only http and https URLs can be captured")
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "metadata", "metadata.google.internal"} or host.endswith((".local", ".internal", ".localhost")):
        raise RenderError("that address is not allowed")
    try:
        found = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise RenderError("that address is not allowed") from exc
    for item in found:
        try:
            address = ipaddress.ip_address(item[4][0])
        except ValueError as exc:
            raise RenderError("that address is not allowed") from exc
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise RenderError("that address is not allowed")
    return parsed.geturl()


CAPTURE_CAP = 8000
CAPTURE_FALLBACK = 800
SCROLL_EXPR = (
    "(() => {"
    " const html = document.documentElement;"
    " const body = document.body;"
    " if (html) html.style.height = 'auto';"
    " if (body) body.style.height = 'auto';"
    " return Math.max("
    " html ? html.scrollHeight : 0,"
    " html ? html.offsetHeight : 0,"
    " body ? body.scrollHeight : 0,"
    " body ? body.offsetHeight : 0);"
    "})()"
)


def fit_capture_height(measured: int, *, cap: int = CAPTURE_CAP) -> int:
    """Use the document height. Never a tall fixed canvas."""
    try:
        height = int(measured)
    except (TypeError, ValueError):
        height = 0
    if height <= 0:
        return CAPTURE_FALLBACK
    return min(cap, height)


def page_height(source_len: int) -> int:
    """Tall enough for a full message. The old 1000x760 viewport clipped long mail."""
    return max(1600, min(20000, 1200 + max(0, source_len) // 4))


def host_chromium() -> str:
    env = os.environ.get("HERMES_BROWSER_EXECUTABLE", "").strip()
    if env and Path(env).is_file():
        return env
    pointer = Path("/etc/hermes/chromium-executable-path")
    if pointer.is_file():
        text = pointer.read_text(encoding="utf-8").strip().splitlines()[:1]
        if text and Path(text[0]).is_file():
            return text[0]
    return ""


def to_container_path(path: Path, home: Path) -> str:
    relative = path.resolve().relative_to(home.resolve())
    return "/opt/data/" + relative.as_posix()


def chrome_argv(binary: str, *, html: str, pdf: str = "", png: str = "", height: int = 1600, user_data: str = "") -> list[str]:
    argv = [
        binary,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        f"--user-data-dir={user_data or '/tmp/herdz-chrome'}",
        f"--window-size=1280,{height}",
    ]
    if pdf:
        argv.append(f"--print-to-pdf={pdf}")
    if png:
        argv.append(f"--screenshot={png}")
    argv.append(html if html.startswith(("http://", "https://", "file://")) else html)
    return argv


def docker_argv(page: str, *, pdf: str = "", png: str = "", height: int = 1600, user_data: str = "/tmp/herdz-chrome") -> list[str]:
    inner = chrome_argv(CONTAINER_CHROME, html=page, pdf=pdf, png=png, height=height, user_data=user_data)
    return ["docker", "exec", "-u", str(CONTAINER_USER), CONTAINER, *inner]


def render_documents(
    html_path: Path,
    pdf_path: Path | None,
    png_path: Path | None,
    *,
    home: Path,
    height: int | None = None,
    runner=None,
) -> None:
    """Write PDF and/or PNG next to an HTML file that is already on disk."""
    text_len = html_path.stat().st_size if html_path.is_file() else 0
    tall = height if height is not None else page_height(text_len)
    run = runner or subprocess.run
    binary = host_chromium()
    if binary:
        _local(binary, html_path, pdf_path, png_path, tall, run)
        return
    _docker(html_path, pdf_path, png_path, home, tall, run)


def pipe_chrome_argv(binary: str, user_data: str) -> list[str]:
    return [
        binary,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        "--remote-debugging-pipe",
        f"--user-data-dir={user_data}",
        "--window-size=1280,800",
        "about:blank",
    ]


def render_url(
    url: str,
    png_path: Path,
    pdf_path: Path | None,
    *,
    home: Path,
    height: int | None = None,
    runner=None,
) -> None:
    """Capture a public URL at its document height. ``height`` is unused; measurement decides."""
    del height, runner
    if not url.startswith(("http://", "https://")):
        raise RenderError("only http and https URLs can be captured")
    binary = host_chromium()
    if binary:
        argv = pipe_chrome_argv(binary, str(png_path.parent / ".chrome-pipe"))
    else:
        del home
        argv = ["docker", "exec", "-i", "-u", str(CONTAINER_USER), CONTAINER, *pipe_chrome_argv(CONTAINER_CHROME, f"/tmp/herdz-chrome-{png_path.stem}")]
    _capture_cdp(argv, url, png_path, pdf_path)


def _local(binary: str, html_path: Path, pdf_path: Path | None, png_path: Path | None, height: int, run) -> None:
    page = str(html_path)
    data = str(html_path.parent / ".chrome")
    if pdf_path is not None:
        _exec(chrome_argv(binary, html=page, pdf=str(pdf_path), height=height, user_data=data), run)
    if png_path is not None:
        _exec(chrome_argv(binary, html=page, png=str(png_path), height=height, user_data=data + "-png"), run)


def _decode_capture(data, *, prefix: bytes) -> bytes:
    try:
        raw = base64.b64decode(str(data or ""), validate=False)
    except (ValueError, TypeError) as exc:
        raise RenderError("Chromium did not write a screenshot") from exc
    if not raw.startswith(prefix):
        raise RenderError("Chromium did not write a screenshot")
    return raw


def _capture_cdp(argv: list[str], url: str, png_path: Path, pdf_path: Path | None) -> None:
    if any(not isinstance(part, str) for part in argv):
        raise RenderError("Chromium arguments must be a list of strings")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    except OSError as exc:
        raise RenderError("Chromium is not available on this host") from exc
    pipe = _Pipe(proc, time.monotonic() + 45)
    try:
        targets = pipe.call("Target.getTargets")
        infos = (targets.get("result") or {}).get("targetInfos") or []
        target = next((item.get("targetId") for item in infos if isinstance(item, dict) and item.get("type") == "page"), "")
        if not target:
            raise RenderError("Chromium did not open a page")
        attached = pipe.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        session = str((attached.get("result") or {}).get("sessionId") or "")
        if not session:
            raise RenderError("Chromium did not open a page")
        pipe.call("Page.enable", session=session)
        pipe.call("Page.navigate", {"url": url}, session=session)
        pipe.wait_for("Page.loadEventFired")
        measured = pipe.call(
            "Runtime.evaluate",
            {"expression": SCROLL_EXPR, "returnByValue": True},
            session=session,
        )
        value = ((measured.get("result") or {}).get("result") or {}).get("value")
        height = fit_capture_height(value)
        pipe.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": height, "deviceScaleFactor": 1, "mobile": False},
            session=session,
        )
        shot = pipe.call(
            "Page.captureScreenshot",
            {
                "format": "png",
                "captureBeyondViewport": True,
                "clip": {"x": 0, "y": 0, "width": 1280, "height": height, "scale": 1},
            },
            session=session,
        )
        png_raw = _decode_capture((shot.get("result") or {}).get("data"), prefix=b"\x89PNG")
        png_path.write_bytes(png_raw)
        if pdf_path is not None:
            printed = pipe.call("Page.printToPDF", {"printBackground": True}, session=session)
            pdf_path.write_bytes(_decode_capture((printed.get("result") or {}).get("data"), prefix=b"%PDF"))
        try:
            pipe.call("Browser.close")
        except RenderError:
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


class _Pipe:
    def __init__(self, proc: subprocess.Popen, deadline: float) -> None:
        self.proc = proc
        self.deadline = deadline
        self.buf = b""
        self.seq = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, *, session: str = "") -> dict:
        self.seq += 1
        ident = self.seq
        msg: dict = {"id": ident, "method": method}
        if params:
            msg["params"] = params
        if session:
            msg["sessionId"] = session
        if self.proc.stdin is None:
            raise RenderError("Chromium is not available on this host")
        self.proc.stdin.write(json.dumps(msg).encode() + b"\0")
        self.proc.stdin.flush()
        while True:
            incoming = self.recv()
            if incoming.get("id") == ident:
                if incoming.get("error"):
                    raise RenderError("Chromium could not capture that page")
                return incoming
            self.events.append(incoming)

    def wait_for(self, method: str) -> None:
        while not any(item.get("method") == method for item in self.events):
            self.events.append(self.recv())

    def recv(self) -> dict:
        while b"\0" not in self.buf:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise RenderError("Chromium timed out")
            stdout = self.proc.stdout
            if stdout is None:
                raise RenderError("Chromium closed before it measured the page")
            ready, _, _ = select.select([stdout], [], [], min(0.5, remaining))
            if not ready:
                if self.proc.poll() is not None:
                    raise RenderError("Chromium closed before it measured the page")
                continue
            chunk = stdout.read(65536)
            if not chunk:
                raise RenderError("Chromium closed before it measured the page")
            self.buf += chunk
        raw, _, rest = self.buf.partition(b"\0")
        self.buf = rest
        try:
            payload = json.loads(raw.decode())
        except json.JSONDecodeError as exc:
            raise RenderError("Chromium returned a response the panel could not read") from exc
        if not isinstance(payload, dict):
            raise RenderError("Chromium returned a response the panel could not read")
        return payload


def _docker(html_path: Path, pdf_path: Path | None, png_path: Path | None, home: Path, height: int, run) -> None:
    page = "file://" + to_container_path(html_path, home)
    pdf_c = to_container_path(pdf_path, home) if pdf_path is not None else ""
    png_c = to_container_path(png_path, home) if png_path is not None else ""
    data = "/tmp/herdz-chrome-" + html_path.stem
    if pdf_c:
        _exec(docker_argv(page, pdf=pdf_c, height=height, user_data=data), run)
    if png_c:
        _exec(docker_argv(page, png=png_c, height=height, user_data=data + "-png"), run)


def _exec(argv: list[str], run) -> None:
    if any(not isinstance(part, str) for part in argv):
        raise RenderError("Chromium arguments must be a list of strings")
    try:
        run(argv, check=False, timeout=45, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        raise RenderError("Chromium timed out") from exc
