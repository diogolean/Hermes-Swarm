#!/usr/bin/env python3
"""Drop two stale lines from Automation's memory file.

Takes a backup, then prints a unified diff. It does not print secrets and
does not touch any other profile.
"""

from __future__ import annotations

import difflib
import sys
from pathlib import Path

DEFAULT = Path("/srv/hermes/profiles/automation/memories/MEMORY.md")


def _gmail_in_gateway(line: str) -> bool:
    low = line.lower()
    return "gmail" in low and "gateway" in low and "container" in low


def _no_browser_tools(line: str) -> bool:
    low = line.lower()
    if "browser" not in low:
        return False
    if "screenshot" not in low and "navigate" not in low:
        return False
    return any(token in low for token in ("no ", "not ", "isn't", "is not", "without", "unavailable", "only browser_vault"))


def stale(line: str) -> bool:
    return _gmail_in_gateway(line) or _no_browser_tools(line)


def rewrite(text: str) -> tuple[str, int]:
    kept = []
    removed = 0
    for line in text.splitlines(keepends=True):
        if stale(line):
            removed += 1
            continue
        kept.append(line)
    return "".join(kept), removed


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    path = Path(args[0]) if args else DEFAULT
    if "captain-first-mate" in path.parts:
        print("refusing to edit captain-first-mate", file=sys.stderr)
        return 2
    if not path.is_file():
        print(f"no memory file at {path}")
        return 0
    original = path.read_text(encoding="utf-8")
    updated, removed = rewrite(original)
    if removed == 0:
        print("no matching lines")
        return 0
    backup = path.with_name(path.name + ".herdz-bak")
    backup.write_text(original, encoding="utf-8")
    path.write_text(updated, encoding="utf-8")
    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        updated.splitlines(keepends=True),
        fromfile=str(path) + ".herdz-bak",
        tofile=str(path),
    )
    sys.stdout.writelines(diff)
    print(f"removed {removed} line(s); backup {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
