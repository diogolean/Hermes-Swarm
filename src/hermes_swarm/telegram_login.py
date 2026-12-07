"""One-time Telegram user login.

The session string is written to a mode-600 file. It is not returned, logged, or
placed in an error message.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from hermes_swarm.connections import ConnectionError


def save_telegram_credentials(path: Path, api_id: str, api_hash: str, phone: str) -> None:
    """Write the three login values. The file is mode 600 and is not returned."""
    ident = api_id.strip()
    digest = api_hash.strip()
    number = phone.strip()
    if not ident or not digest or not number:
        raise ConnectionError("missing TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE")
    if not ident.isdigit() or not 4 <= len(ident) <= 12:
        raise ConnectionError("telegram login failed")
    if len(digest) > 64 or any(char in digest for char in "\n\r\x00 "):
        raise ConnectionError("telegram login failed")
    local = number[1:] if number.startswith("+") else number
    if len(number) > 20 or not local.isdigit() or any(char in number for char in "\n\r\x00 "):
        raise ConnectionError("telegram login failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"TELEGRAM_API_ID={ident}\nTELEGRAM_API_HASH={digest}\nTELEGRAM_PHONE={number}\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)


def store_user_session(path: Path, session: str) -> None:
    text = session.strip()
    if len(text) < 8 or any(char in text for char in "\n\r"):
        raise ConnectionError("telegram login failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def begin_telegram_login(api_id: str, api_hash: str, phone: str, store) -> None:
    """Ask Telegram to send a login code. The hash and the pending session stay encrypted."""
    if not api_id.isdigit() or not api_hash.strip() or not phone.strip():
        raise ConnectionError("missing TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE")
    try:
        from telethon.sessions import StringSession
        from telethon.sync import TelegramClient
    except ImportError as exc:
        raise ConnectionError("telegram login failed") from exc
    client = TelegramClient(StringSession(), int(api_id), api_hash.strip())
    try:
        client.connect()
        sent = client.send_code_request(phone.strip())
        phone_code_hash = str(getattr(sent, "phone_code_hash", "") or "")
        pending = client.session.save()
    except ConnectionError:
        raise
    except Exception as exc:
        raise ConnectionError("telegram login failed") from exc
    finally:
        client.disconnect()
    if not phone_code_hash or not pending:
        raise ConnectionError("telegram login failed")
    store.put(
        "telegram:pending",
        {
            "phone_code_hash": phone_code_hash,
            "session": pending,
            "phone": phone.strip(),
            "api_id": api_id,
            "api_hash": api_hash.strip(),
        },
    )


def finish_pending_login(code: str, password: str, store, path: Path) -> dict[str, bool]:
    """Complete the code step. The session file is mode 600 and is not returned."""
    pending = store.get("telegram:pending") or {}
    api_id = str(pending.get("api_id") or "")
    api_hash = str(pending.get("api_hash") or "")
    phone = str(pending.get("phone") or "")
    phone_code_hash = str(pending.get("phone_code_hash") or "")
    saved = str(pending.get("session") or "")
    cleaned = "".join(code.split())
    if not api_id.isdigit() or not api_hash or not phone or not phone_code_hash or not saved:
        raise ConnectionError("telegram login failed")
    if not cleaned or len(cleaned) > 16 or not cleaned.isdigit():
        raise ConnectionError("telegram login failed")
    try:
        from telethon.errors import SessionPasswordNeededError
        from telethon.sessions import StringSession
        from telethon.sync import TelegramClient
    except ImportError as exc:
        raise ConnectionError("telegram login failed") from exc
    client = TelegramClient(StringSession(saved), int(api_id), api_hash)
    try:
        client.connect()
        try:
            client.sign_in(phone=phone, code=cleaned, phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            if not password.strip():
                raise ConnectionError("telegram cloud password required") from None
            client.sign_in(password=password)
        session = client.session.save()
    except ConnectionError:
        raise
    except Exception as exc:
        raise ConnectionError("telegram login failed") from exc
    finally:
        client.disconnect()
    store_user_session(path, session)
    return {"ok": True}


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
