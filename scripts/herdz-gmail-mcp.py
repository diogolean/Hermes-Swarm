#!/usr/bin/env python3
"""Forward MCP stdio frames to the HERDZ Gmail socket.

The gateway container runs this file. It does not read tokens. HERDZ listens
on the socket and attaches the Gmail access token there.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading

DEFAULT_SOCK = "/opt/data/swarm-bot/gmail-mcp.sock"


def main() -> int:
    profile = "general"
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--profile":
        profile = args[1]
    if not profile or len(profile) > 48 or any(char in profile for char in "\r\n/\\"):
        return 2
    path = os.environ.get("HERDZ_GMAIL_SOCK", DEFAULT_SOCK)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError:
        return 1
    try:
        sock.sendall((json.dumps({"profile": profile}) + "\n").encode())
    except OSError:
        return 1

    def outbound() -> None:
        # os.read returns as soon as a line is available. A buffered read(65536)
        # waits for 64 KiB or EOF, so a newline initialize never reaches the socket.
        fd = sys.stdin.buffer.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                sock.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    threading.Thread(target=outbound, daemon=True).start()
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
