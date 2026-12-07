#!/usr/bin/env python3
"""Set dashboard.public_url so Tailscale Serve can open the chat socket.

Does not print the config. Does not change the dashboard image.
"""

from __future__ import annotations

import sys
from pathlib import Path

URL = "https://hermes-swarm.tail4bd83a.ts.net"
PATH = Path("/srv/hermes/config.yaml")


def main() -> int:
    text = PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    if any(line.strip() == f'public_url: "{URL}"' or line.strip() == f"public_url: {URL}" for line in lines):
        return 0
    insert_at = None
    for index, line in enumerate(lines):
        if line.startswith("dashboard:"):
            insert_at = index + 1
            break
    if insert_at is None:
        print("dashboard block was not found", file=sys.stderr)
        return 1
    lines.insert(insert_at, f'  public_url: "{URL}"')
    PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    PATH.chmod(0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
