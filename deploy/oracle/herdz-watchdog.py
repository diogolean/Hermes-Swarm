#!/usr/bin/env python3
"""Host watchdog entry. Zero model tokens when the fleet is healthy."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if SRC.is_dir():
    sys.path.insert(0, str(SRC))

from hermes_swarm.repair import autofix_from_health
from hermes_swarm.watchdog import default_home, run_watchdog


def _ask_developer(prompt: str) -> None:
    home = default_home()
    token_path = home / "secrets" / "herdz-ask-token"
    token = os.environ.get("HERDZ_ASK_TOKEN", "").strip()
    if not token and token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        return
    import urllib.request

    payload = json.dumps(
        {
            "agent": "developer",
            "message": prompt,
            "record": True,
            "history": False,
            "peer_chars": 0,
        }
    ).encode()
    request = urllib.request.Request(
        os.environ.get("HERDZ_ASK_URL", "http://127.0.0.1:9120/api/ask"),
        data=payload,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=180).read()
    except Exception:
        return


def main() -> int:
    home = default_home()
    skip_host = os.environ.get("HERDZ_WATCHDOG_SKIP_HOST", "") == "1"

    def fixer(health: dict) -> dict:
        ask = None if os.environ.get("HERDZ_AUTOFIX_ASK", "1") == "0" else _ask_developer
        return autofix_from_health(home, health, ask=ask)

    result = run_watchdog(home, skip_host=skip_host, invoke_fixer=fixer)
    status = result.get("status") or {}
    print(json.dumps({"status": status.get("status"), "invoked": result.get("invoked"), "issues": len(status.get("issues") or [])}))
    return 0 if status.get("status") == "healthy" else 1


if __name__ == "__main__":
    raise SystemExit(main())
