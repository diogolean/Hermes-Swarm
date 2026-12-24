#!/usr/bin/env python3
"""Allowlisted host repair helper. No Docker socket or SSH keys."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if SRC.is_dir():
    sys.path.insert(0, str(SRC))

from hermes_swarm.repair import RepairError, dispatch


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: herdz-repair.py OP [json]", file=sys.stderr)
        return 2
    op = argv[1]
    payload = {"op": op}
    if len(argv) > 2:
        try:
            extra = json.loads(argv[2])
        except json.JSONDecodeError:
            print("error: request must be JSON", file=sys.stderr)
            return 2
        if isinstance(extra, dict):
            payload.update(extra)
            payload["op"] = op
    try:
        result = dispatch(payload)
    except RepairError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(result))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
