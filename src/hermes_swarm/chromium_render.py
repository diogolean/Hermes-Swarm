"""Render HTML with Chromium.

The panel process is on the host and has no browser. The gateway container
has Chrome for Testing and sees this tree at ``/opt/data``. A host binary in
``HERMES_BROWSER_EXECUTABLE`` is used when it exists. Commands are argv lists.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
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
FALLBACK_WINDOW = 1600
HELPER_NAME = "herdz-chrome-capture"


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
        argv.append("--no-pdf-header-footer")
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


def install_capture_helper(home: Path) -> Path:
    """Copy the stdlib capture helper into the Hermes home. The container sees it at /opt/data/bin."""
    from hermes_swarm.paths import repo_root

    source = repo_root() / "scripts" / "herdz-chrome-capture.py"
    text = source.read_text(encoding="utf-8") if source.is_file() else ""
    if "pass_fds" not in text:
        raise RenderError("capture helper is missing")
    destination = Path(home) / "bin" / HELPER_NAME
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = text if text.endswith("\n") else text + "\n"
    digest = hashlib.sha256(payload.encode()).hexdigest()
    current = hashlib.sha256(destination.read_bytes()).hexdigest() if destination.is_file() else ""
    if current == digest:
        return destination
    destination.write_text(payload, encoding="utf-8")
    uid = int(os.environ.get("HERMES_ARTIFACT_UID") or os.environ.get("HERMES_UID") or "10000")
    gid = int(os.environ.get("HERMES_ARTIFACT_GID") or os.environ.get("HERMES_GID") or "10000")
    try:
        os.chown(destination, uid, gid)
    except OSError:
        pass
    destination.chmod(0o755)
    return destination


def helper_argv(home: Path, chrome: str, url: str, png: str, pdf: str = "") -> list[str]:
    """Panel-side command. It does not pass fds 3 or 4 and does not open a debug port."""
    binary = host_chromium()
    command = [
        sys.executable if binary else "python3",
        str((Path(home) / "bin" / HELPER_NAME) if binary else f"/opt/data/bin/{HELPER_NAME}"),
        "--chrome",
        chrome,
        "--url",
        url,
        "--png",
        png,
    ]
    if pdf:
        command.extend(["--pdf", pdf])
    if binary:
        return command
    return ["docker", "exec", "-u", str(CONTAINER_USER), CONTAINER, *command]


def render_url(
    url: str,
    png_path: Path,
    pdf_path: Path | None,
    *,
    home: Path,
    height: int | None = None,
    runner=None,
) -> dict:
    """Capture a public URL. The result says when the image was shortened or the short fallback was used."""
    del height
    if not url.startswith(("http://", "https://")):
        raise RenderError("only http and https URLs can be captured")
    run = runner or subprocess.run
    try:
        install_capture_helper(home)
    except (OSError, RenderError):
        _screenshot_fallback(url, png_path, pdf_path, home=home, run=run)
        return {"fallback": True, "truncated": False, "height": 0, "captured": FALLBACK_WINDOW, "warning": _FALLBACK_WARNING, "status": 0, "parts": []}
    binary = host_chromium()
    chrome = binary or CONTAINER_CHROME
    png = str(png_path) if binary else to_container_path(png_path, home)
    pdf = ""
    if pdf_path is not None:
        pdf = str(pdf_path) if binary else to_container_path(pdf_path, home)
    argv = helper_argv(home, chrome, url, png, pdf)
    result = _helper_result(argv, png_path, pdf_path, run)
    if result is not None and result.get("ok"):
        return _notes(result)
    _screenshot_fallback(url, png_path, pdf_path, home=home, run=run)
    detail = str((result or {}).get("error") or "").strip()
    warning = _FALLBACK_WARNING if not detail else f"{_FALLBACK_WARNING} {detail}"
    return {"fallback": True, "truncated": False, "height": 0, "captured": FALLBACK_WINDOW, "warning": warning[:400], "status": 0, "parts": []}


_FALLBACK_WARNING = "full-page capture failed; saved a 1600px screenshot instead"


def _notes(result: dict) -> dict:
    warning = str(result.get("warning") or "")
    status = int(result.get("status") or 0)
    if status >= 400 and "HTTP" not in warning:
        warning = f"HTTP {status}"
    return {
        "fallback": bool(result.get("fallback")),
        "truncated": bool(result.get("truncated")),
        "height": int(result.get("height") or 0),
        "captured": int(result.get("captured") or 0),
        "warning": warning,
        "status": status,
        "parts": [str(name) for name in result.get("parts") or []],
    }


def _helper_result(argv: list[str], png_path: Path, pdf_path: Path | None, run) -> dict | None:
    if any(not isinstance(part, str) for part in argv):
        return None
    try:
        completed = run(argv, check=False, timeout=90, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    stdout = getattr(completed, "stdout", b"") or b""
    if isinstance(stdout, str):
        stdout = stdout.encode()
    result: dict = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(b"{"):
            try:
                payload = json.loads(stripped.decode())
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                result = payload
    if not result.get("ok"):
        return result
    png_ok = png_path.is_file() and png_path.read_bytes().startswith(b"\x89PNG")
    part_ok = any((png_path.parent / str(name)).is_file() for name in result.get("parts") or [])
    if not png_ok and not part_ok:
        return {"ok": False, "error": "Chromium did not write a screenshot"}
    if pdf_path is not None and (not pdf_path.is_file() or not pdf_path.read_bytes().startswith(b"%PDF")):
        return {"ok": False, "error": "Chromium did not write a PDF"}
    return result


def _screenshot_fallback(url: str, png_path: Path, pdf_path: Path | None, *, home: Path, run) -> None:
    """Short screenshot when scrolling capture fails. The profile is a fresh temp dir."""
    binary = host_chromium()
    if binary:
        _local_url(binary, url, png_path, pdf_path, FALLBACK_WINDOW, run)
    else:
        png_c = to_container_path(png_path, home)
        pdf_c = to_container_path(pdf_path, home) if pdf_path is not None else ""
        profile = _container_profile(run)
        try:
            if pdf_c:
                _exec(docker_argv(url, pdf=pdf_c, height=FALLBACK_WINDOW, user_data=profile), run)
            _exec(docker_argv(url, png=png_c, height=FALLBACK_WINDOW, user_data=profile), run)
        finally:
            _container_remove(run, profile)
    if not png_path.is_file() or not png_path.read_bytes().startswith(b"\x89PNG"):
        raise RenderError("Chromium could not capture that page")


def _container_profile(run) -> str:
    code = "import tempfile; print(tempfile.mkdtemp(prefix='herdz-chrome-', dir='/tmp'), end='')"
    try:
        completed = run(
            ["docker", "exec", "-u", str(CONTAINER_USER), CONTAINER, "python3", "-c", code],
            check=False,
            timeout=20,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        completed = None
    raw = b"" if completed is None else (getattr(completed, "stdout", b"") or b"")
    if isinstance(raw, str):
        raw = raw.encode()
    path = raw.decode().strip()
    rest = path[len("/tmp/herdz-chrome-") :] if path.startswith("/tmp/herdz-chrome-") else ""
    if rest and "/" not in rest and ".." not in rest:
        return path
    return "/tmp/herdz-chrome-" + uuid.uuid4().hex


def _container_remove(run, path: str) -> None:
    if not path.startswith("/tmp/herdz-chrome-") or ".." in path:
        return
    try:
        run(
            ["docker", "exec", "-u", str(CONTAINER_USER), CONTAINER, "rm", "-rf", path],
            check=False,
            timeout=20,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _local(binary: str, html_path: Path, pdf_path: Path | None, png_path: Path | None, height: int, run) -> None:
    page = str(html_path)
    data = str(html_path.parent / ".chrome")
    if pdf_path is not None:
        _exec(chrome_argv(binary, html=page, pdf=str(pdf_path), height=height, user_data=data), run)
    if png_path is not None:
        _exec(chrome_argv(binary, html=page, png=str(png_path), height=height, user_data=data + "-png"), run)


def _local_url(binary: str, url: str, png_path: Path, pdf_path: Path | None, height: int, run) -> None:
    data = tempfile.mkdtemp(prefix="herdz-chrome-", dir="/tmp")
    try:
        if pdf_path is not None:
            _exec(chrome_argv(binary, html=url, pdf=str(pdf_path), height=height, user_data=data), run)
        _exec(chrome_argv(binary, html=url, png=str(png_path), height=height, user_data=data + "-png"), run)
    finally:
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(data + "-png", ignore_errors=True)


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
