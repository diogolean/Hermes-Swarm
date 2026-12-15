#!/usr/bin/env python3
"""Capture one public page with the container's Chromium.

Chrome's ``--remote-debugging-pipe`` reads commands on fd 3 and writes
responses on fd 4. ``docker exec`` does not forward those descriptors, so
this helper runs inside the container and creates the pipes itself.
Stdlib only. No TCP port.
"""

from __future__ import annotations

import base64
import json
import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

CAPTURE_CAP = 8000
CAPTURE_FALLBACK = 800
CAPTURE_PAD = 16
SCROLL_EXPR = (
    "(() => {"
    " const html = document.documentElement;"
    " const body = document.body;"
    " if (html) html.style.height = 'auto';"
    " if (body) body.style.height = 'auto';"
    " const margin = body ? parseFloat(getComputedStyle(body).marginBottom) || 0 : 0;"
    " const bottom = html ? html.getBoundingClientRect().bottom : 0;"
    " return Math.max("
    " html ? html.scrollHeight : 0,"
    " body ? body.scrollHeight : 0,"
    " bottom + margin,"
    " html ? html.offsetHeight : 0,"
    " body ? body.offsetHeight : 0);"
    "})()"
)
FRAME_EXPR = "new Promise(r => requestAnimationFrame(() => r(true)))"


def fit_capture_height(measured: int) -> int:
    try:
        height = int(measured)
    except (TypeError, ValueError):
        height = 0
    if height <= 0:
        return CAPTURE_FALLBACK
    return min(CAPTURE_CAP, height)


def padded_height(measured: int) -> int:
    """Document height plus a few pixels so the last line is not clipped."""
    try:
        raw = int(measured)
    except (TypeError, ValueError):
        raw = 0
    if raw <= 0:
        return CAPTURE_FALLBACK
    return min(CAPTURE_CAP, raw + CAPTURE_PAD)


def _reserve(target: int) -> None:
    """Hold fd ``target`` so later pipes are numbered above it."""
    try:
        os.fstat(target)
        return
    except OSError:
        pass
    placeholder = os.open(os.devnull, os.O_RDONLY)
    if placeholder != target:
        os.dup2(placeholder, target)
        os.close(placeholder)


def _chrome_ends() -> tuple[int, int]:
    """Return (helper_read, helper_write). Chrome gets the other ends as fds 3 and 4."""
    _reserve(3)
    _reserve(4)
    chrome_read, helper_write = os.pipe()
    helper_read, chrome_write = os.pipe()
    os.dup2(chrome_read, 3)
    os.dup2(chrome_write, 4)
    os.close(chrome_read)
    os.close(chrome_write)
    os.set_inheritable(3, True)
    os.set_inheritable(4, True)
    return helper_read, helper_write


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _read_msg(fd: int, buf: bytearray, deadline: float, proc: subprocess.Popen | None = None) -> tuple[dict, bytearray]:
    while b"\0" not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("chromium timed out")
        ready, _, _ = select.select([fd], [], [], min(0.2, remaining))
        if not ready:
            if proc is not None and proc.poll() is not None:
                raise EOFError("chromium pipe closed")
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            raise EOFError("chromium pipe closed")
        buf.extend(chunk)
    raw, _, rest = bytes(buf).partition(b"\0")
    payload = json.loads(raw.decode())
    if not isinstance(payload, dict):
        raise ValueError("chromium response")
    return payload, bytearray(rest)


class _Session:
    def __init__(self, proc: subprocess.Popen, read_fd: int, write_fd: int, deadline: float) -> None:
        self.proc = proc
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.deadline = deadline
        self.buf = bytearray()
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
        _write_all(self.write_fd, json.dumps(msg).encode() + b"\0")
        while True:
            incoming, self.buf = _read_msg(self.read_fd, self.buf, self.deadline, self.proc)
            if incoming.get("id") == ident:
                if incoming.get("error"):
                    raise RuntimeError("chromium could not capture that page")
                return incoming
            self.events.append(incoming)

    def wait_for(self, method: str) -> None:
        while not any(item.get("method") == method for item in self.events):
            incoming, self.buf = _read_msg(self.read_fd, self.buf, self.deadline, self.proc)
            self.events.append(incoming)


def _decode(data, prefix: bytes) -> bytes:
    raw = base64.b64decode(str(data or ""), validate=False)
    if not raw.startswith(prefix):
        raise RuntimeError("screenshot was empty")
    return raw


def _own(path: Path) -> None:
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def capture(chrome: str, url: str, png: Path, pdf: Path | None) -> dict:
    if not url.startswith(("http://", "https://")):
        raise RuntimeError("only http and https URLs can be captured")
    png.parent.mkdir(parents=True, exist_ok=True)
    user_data = str(png.parent / ".chrome-pipe")
    Path(user_data).mkdir(parents=True, exist_ok=True)
    helper_read, helper_write = _chrome_ends()
    argv = [
        chrome,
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
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(3, 4),
    )
    os.close(3)
    os.close(4)
    try:
        session = _Session(proc, helper_read, helper_write, time.monotonic() + 40)
        targets = session.call("Target.getTargets")
        infos = (targets.get("result") or {}).get("targetInfos") or []
        target = next((item.get("targetId") for item in infos if isinstance(item, dict) and item.get("type") == "page"), "")
        if not target:
            raise RuntimeError("chromium did not open a page")
        attached = session.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        sid = str((attached.get("result") or {}).get("sessionId") or "")
        if not sid:
            raise RuntimeError("chromium did not open a page")
        session.call("Page.enable", session=sid)
        session.call("Page.navigate", {"url": url}, session=sid)
        session.wait_for("Page.loadEventFired")
        height = _page_height(session, sid)
        _set_viewport(session, sid, height)
        session.call(
            "Runtime.evaluate",
            {"expression": FRAME_EXPR, "awaitPromise": True, "returnByValue": True},
            session=sid,
        )
        again = _page_height(session, sid)
        if again != height:
            height = again
            _set_viewport(session, sid, height)
        shot = session.call(
            "Page.captureScreenshot",
            {
                "format": "png",
                "captureBeyondViewport": True,
                "clip": {"x": 0, "y": 0, "width": 1280, "height": height, "scale": 1},
            },
            session=sid,
        )
        png.write_bytes(_decode((shot.get("result") or {}).get("data"), b"\x89PNG"))
        _own(png)
        if pdf is not None:
            printed = session.call(
                "Page.printToPDF",
                {"printBackground": True, "displayHeaderFooter": False},
                session=sid,
            )
            pdf.write_bytes(_decode((printed.get("result") or {}).get("data"), b"%PDF"))
            _own(pdf)
        sidecar = {
            "message_id": "",
            "thread_id": "",
            "from": "",
            "to": "",
            "date": "",
            "subject": "",
            "attachment_filename": "",
            "source_url": url,
        }
        meta = png.parent / (png.name + ".meta.json")
        meta.write_text(json.dumps(sidecar), encoding="utf-8")
        _own(meta)
        try:
            session.call("Browser.close")
        except (RuntimeError, TimeoutError, EOFError, json.JSONDecodeError):
            pass
        return {"ok": True, "height": height, "png": str(png), "pdf": str(pdf or "")}
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for fd in (helper_read, helper_write):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(user_data, ignore_errors=True)


def _page_height(session: _Session, sid: str) -> int:
    measured = session.call(
        "Runtime.evaluate",
        {"expression": SCROLL_EXPR, "returnByValue": True},
        session=sid,
    )
    value = ((measured.get("result") or {}).get("result") or {}).get("value")
    return padded_height(value)


def _set_viewport(session: _Session, sid: str, height: int) -> None:
    session.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1280, "height": height, "deviceScaleFactor": 1, "mobile": False},
        session=sid,
    )


def _args(argv: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    index = 1
    while index < len(argv):
        key = argv[index]
        if key.startswith("--") and index + 1 < len(argv):
            found[key[2:]] = argv[index + 1]
            index += 2
            continue
        index += 1
    return found


def main(argv: list[str] | None = None) -> int:
    args = _args(sys.argv if argv is None else argv)
    url = args.get("url") or ""
    chrome = args.get("chrome") or ""
    png = args.get("png") or ""
    pdf = args.get("pdf") or ""
    try:
        if not chrome or not png:
            raise RuntimeError("chromium pipe closed")
        result = capture(chrome, url, Path(png), Path(pdf) if pdf else None)
    except (RuntimeError, TimeoutError, EOFError, OSError, json.JSONDecodeError, ValueError) as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc) or "chromium pipe closed"}) + "\n")
        return 1
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
