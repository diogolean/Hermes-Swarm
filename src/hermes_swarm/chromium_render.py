"""Render HTML with Chromium.

The panel process is on the host and has no browser. The gateway container
has Chrome for Testing and sees this tree at ``/opt/data``. A host binary in
``HERMES_BROWSER_EXECUTABLE`` is used when it exists. Commands are argv lists.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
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


def render_url(
    url: str,
    png_path: Path,
    pdf_path: Path | None,
    *,
    home: Path,
    height: int = 12000,
    runner=None,
) -> None:
    if not url.startswith(("http://", "https://")):
        raise RenderError("only http and https URLs can be captured")
    run = runner or subprocess.run
    binary = host_chromium()
    if binary:
        _local_url(binary, url, png_path, pdf_path, height, run)
        return
    png_c = to_container_path(png_path, home)
    pdf_c = to_container_path(pdf_path, home) if pdf_path is not None else ""
    data = f"/tmp/herdz-chrome-{png_path.stem}"
    if pdf_c:
        _exec(docker_argv(url, pdf=pdf_c, height=height, user_data=data), run)
    _exec(docker_argv(url, png=png_c, height=height, user_data=data + "-png"), run)


def _local(binary: str, html_path: Path, pdf_path: Path | None, png_path: Path | None, height: int, run) -> None:
    page = str(html_path)
    data = str(html_path.parent / ".chrome")
    if pdf_path is not None:
        _exec(chrome_argv(binary, html=page, pdf=str(pdf_path), height=height, user_data=data), run)
    if png_path is not None:
        _exec(chrome_argv(binary, html=page, png=str(png_path), height=height, user_data=data + "-png"), run)


def _local_url(binary: str, url: str, png_path: Path, pdf_path: Path | None, height: int, run) -> None:
    data = str(png_path.parent / ".chrome")
    if pdf_path is not None:
        _exec(chrome_argv(binary, html=url, pdf=str(pdf_path), height=height, user_data=data), run)
    _exec(chrome_argv(binary, html=url, png=str(png_path), height=height, user_data=data + "-png"), run)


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
