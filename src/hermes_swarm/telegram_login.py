"""One-time Telegram user login.

The session string is written to a mode-600 file. It is not returned, logged, or
placed in an error message.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from hermes_swarm.connections import ConnectionError


def store_user_session(path: Path, session: str) -> None:
    text = session.strip()
    if len(text) < 8 or any(char in text for char in "\n\r"):
        raise ConnectionError("telegram login failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def finish_telegram_login(code: str, writer: Callable[[str], str], path: Path) -> dict[str, bool]:
    """Exchange a login code for a session file. The result is only ``{"ok": True}``."""
    cleaned = "".join(code.split())
    if not cleaned or len(cleaned) > 16 or not cleaned.isdigit():
        raise ConnectionError("telegram login failed")
    try:
        session = writer(cleaned)
    except ConnectionError:
        raise
    except Exception as exc:
        raise ConnectionError("telegram login failed") from exc
    try:
        store_user_session(path, session)
    except ConnectionError:
        raise
    except Exception as exc:
        raise ConnectionError("telegram login failed") from exc
    return {"ok": True}
