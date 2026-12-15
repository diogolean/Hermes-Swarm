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
import signal
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

CAPTURE_CAP = 20000
VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 1200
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
                err = incoming.get("error")
                if err:
                    if isinstance(err, dict):
                        message = str(err.get("message") or "chromium could not capture that page")
                        code = err.get("code")
                        text = f"{message} ({code})" if code is not None else message
                    else:
                        text = str(err)
                    raise RuntimeError(text[:300])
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


def scroll_plan(total: int, viewport: int = VIEWPORT_HEIGHT) -> list[tuple[int, int, str]]:
    """Return (scroll_y, rows_to_keep, align) for a small viewport.

    A short page keeps the top rows. The last tile of a taller page keeps the
    bottom rows, which drops the overlap caused by scroll clamping.
    """
    if viewport <= 0:
        raise ValueError("viewport")
    if total <= viewport:
        return [(0, max(total, 1), "top")]
    plan: list[tuple[int, int, str]] = []
    offset = 0
    while offset + viewport < total:
        plan.append((offset, viewport, "top"))
        offset += viewport
    plan.append((offset, total - offset, "bottom"))
    return plan


def capture_limit(raw: int) -> tuple[int, bool]:
    """Return (pixels to save, truncated). The real document may be taller than the cap."""
    try:
        measured = int(raw)
    except (TypeError, ValueError):
        measured = 0
    if measured <= 0:
        return CAPTURE_FALLBACK, False
    wanted = measured + CAPTURE_PAD
    if wanted > CAPTURE_CAP:
        return CAPTURE_CAP, True
    return wanted, False


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _paeth(left: int, up: int, upper_left: int) -> int:
    estimate = left + up - upper_left
    if abs(estimate - left) <= abs(estimate - up) and abs(estimate - left) <= abs(estimate - upper_left):
        return left
    if abs(estimate - up) <= abs(estimate - upper_left):
        return up
    return upper_left


def _decode_png(blob: bytes) -> tuple[int, int, int, int, list[bytes]]:
    if not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("png")
    pos = 8
    width = height = color = 0
    idat = b""
    while pos + 8 <= len(blob):
        length = struct.unpack(">I", blob[pos : pos + 4])[0]
        tag = blob[pos + 4 : pos + 8]
        data = blob[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", data)
            if depth != 8 or compression or filtering or interlace or color not in {2, 6}:
                raise ValueError("png")
        elif tag == b"IDAT":
            idat += data
        elif tag == b"IEND":
            break
    channels = 4 if color == 6 else 3
    stride = width * channels
    raw = zlib.decompress(idat)
    rows: list[bytes] = []
    cursor = 0
    previous = bytearray(stride)
    for _ in range(height):
        filt = raw[cursor]
        scan = bytearray(raw[cursor + 1 : cursor + 1 + stride])
        cursor += 1 + stride
        if filt == 1:
            for index in range(stride):
                left = scan[index - channels] if index >= channels else 0
                scan[index] = (scan[index] + left) & 255
        elif filt == 2:
            for index in range(stride):
                scan[index] = (scan[index] + previous[index]) & 255
        elif filt == 3:
            for index in range(stride):
                left = scan[index - channels] if index >= channels else 0
                scan[index] = (scan[index] + ((left + previous[index]) // 2)) & 255
        elif filt == 4:
            for index in range(stride):
                left = scan[index - channels] if index >= channels else 0
                up = previous[index]
                upper_left = previous[index - channels] if index >= channels else 0
                scan[index] = (scan[index] + _paeth(left, up, upper_left)) & 255
        elif filt != 0:
            raise ValueError("png")
        previous = scan
        rows.append(bytes(scan))
    return width, height, color, channels, rows


def _encode_png(width: int, color: int, rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, len(rows), 8, color, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def stitch_pngs(parts: list[bytes]) -> bytes:
    """Join same-width PNGs vertically. Stdlib only."""
    rows: list[bytes] = []
    width = color = channels = 0
    for blob in parts:
        part_width, _part_height, part_color, part_channels, part_rows = _decode_png(blob)
        if not rows:
            width, color, channels = part_width, part_color, part_channels
        elif part_width != width or part_color != color or part_channels != channels:
            raise ValueError("png")
        rows.extend(part_rows)
    return _encode_png(width, color, rows)


def crop_png(blob: bytes, keep: int, *, align: str = "top") -> bytes:
    """Keep the top or bottom rows. A last tile uses the bottom to drop overlap."""
    width, height, color, _channels, rows = _decode_png(blob)
    if keep >= height:
        return blob
    if keep <= 0:
        raise ValueError("png")
    chosen = rows[-keep:] if align == "bottom" else rows[:keep]
    return _encode_png(width, color, chosen)


def _own(path: Path) -> None:
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def capture(chrome: str, url: str, png: Path, pdf: Path | None) -> dict:
    if not url.startswith(("http://", "https://")):
        raise RuntimeError("only http and https URLs can be captured")
    png.parent.mkdir(parents=True, exist_ok=True)
    profile = Path(tempfile.mkdtemp(prefix="herdz-chrome-", dir="/tmp"))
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
        f"--user-data-dir={profile}",
        "--window-size=1280,1200",
        "about:blank",
    ]
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(3, 4),
            start_new_session=True,
        )
        os.close(3)
        os.close(4)
        session = _Session(proc, helper_read, helper_write, time.monotonic() + 80)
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
        status = _http_status(session, sid)
        first = _raw_height(session, sid)
        _set_viewport(session, sid, VIEWPORT_HEIGHT)
        session.call(
            "Runtime.evaluate",
            {"expression": FRAME_EXPR, "awaitPromise": True, "returnByValue": True},
            session=sid,
        )
        second = _raw_height(session, sid)
        real = max(first, second)
        captured, truncated = capture_limit(real)
        tiles = _scroll_tiles(session, sid, captured)
        parts: list[str] = []
        try:
            png.write_bytes(tiles[0] if len(tiles) == 1 else stitch_pngs(tiles))
            _own(png)
        except (ValueError, zlib.error, OSError):
            stem = png.stem
            for index, blob in enumerate(tiles, start=1):
                part = png.parent / f"{stem}-{index}.png"
                part.write_bytes(blob)
                _own(part)
                parts.append(part.name)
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
        warning = f"HTTP {status}" if status >= 400 else ""
        return {
            "ok": True,
            "height": real,
            "captured": captured,
            "truncated": truncated,
            "fallback": False,
            "status": status,
            "warning": warning,
            "parts": parts,
            "png": str(png),
            "pdf": str(pdf or ""),
        }
    finally:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
        if proc is not None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for fd in (helper_read, helper_write):
            try:
                os.close(fd)
            except OSError:
                pass
        _remove_profile(profile)


def _evaluated(session: _Session, sid: str, expression: str):
    measured = session.call(
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True},
        session=sid,
    )
    return ((measured.get("result") or {}).get("result") or {}).get("value")


def _raw_height(session: _Session, sid: str) -> int:
    try:
        return max(0, int(_evaluated(session, sid, SCROLL_EXPR)))
    except (TypeError, ValueError):
        return 0


def _http_status(session: _Session, sid: str) -> int:
    try:
        return int(
            _evaluated(
                session,
                sid,
                "(() => { const nav = performance.getEntriesByType('navigation')[0]; return nav ? (nav.responseStatus || 0) : 0; })()",
            )
        )
    except (TypeError, ValueError):
        return 0


def _scroll_tiles(session: _Session, sid: str, captured: int) -> list[bytes]:
    tiles = []
    for index, (offset, keep, align) in enumerate(scroll_plan(captured, VIEWPORT_HEIGHT)):
        if index == 1:
            _evaluated(session, sid, _HIDE_FIXED)
        _evaluated(session, sid, f"window.scrollTo(0,{int(offset)})")
        _evaluated(session, sid, _SCROLL_WAIT)
        shot = session.call("Page.captureScreenshot", {"format": "png"}, session=sid)
        blob = _decode((shot.get("result") or {}).get("data"), b"\x89PNG")
        tiles.append(crop_png(blob, keep, align=align))
    return tiles


_HIDE_FIXED = (
    "(() => {"
    " const id = 'herdz-hide-fixed';"
    " if (!document.getElementById(id)) {"
    "  const style = document.createElement('style');"
    "  style.id = id;"
    "  style.textContent = '.herdz-unfixed{visibility:hidden !important;}';"
    "  document.documentElement.appendChild(style);"
    " }"
    " for (const el of document.querySelectorAll('*')) {"
    "  const pos = getComputedStyle(el).position;"
    "  if (pos === 'fixed' || pos === 'sticky') el.classList.add('herdz-unfixed');"
    " }"
    " return true;"
    "})()"
)
_SCROLL_WAIT = (
    "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(() => r(true), 150))))"
)


def _remove_profile(path: Path) -> None:
    for _ in range(5):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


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
