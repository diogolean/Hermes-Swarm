"""Gmail OAuth for the HERDZ panel, using the existing Web client.

The browser returns to the same public callback as panel login. Login states
start with ``hl_``. Gmail states start with ``hg_``. Tokens are written only
to the encrypted connection store. The client secret is never stored or logged.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from hermes_swarm.connections import ConnectionError
from hermes_swarm.oauth_dcr import TokenStore, pkce_pair
from hermes_swarm.public_origin import PUBLIC_ORIGIN

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v3/userinfo"
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
ACCOUNT_KEY = "account:gmail"
PENDING_PREFIX = "gmail:"
STATE_TTL = 600
REFRESH_SKEW = 120
REFRESH_INTERVAL = 600
GMAIL_SCOPES = (
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
)
GATEWAY_NOTE = (
    "Restart the Hermes gateway after you choose which agents get Gmail. "
    "The panel stays up. Token refresh does not need a restart."
)
_refresh_lock = threading.Lock()


class GmailReconnect(ConnectionError):
    """The refresh token was revoked. The owner has to connect again."""


def remove_plaintext_google_token(home: Path) -> None:
    """Delete the old authorized-user file. Do not read it."""
    path = Path(home) / "google_token.json"
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return


def account_record(store: TokenStore) -> dict:
    record = store.get(ACCOUNT_KEY) or {}
    return record if isinstance(record, dict) else {}


def consume_grant(store: TokenStore) -> tuple[str, bool]:
    """Return and clear a one-shot agent grant saved by the OAuth callback."""
    raw = store.get("gmail:grant") or {}
    store.delete("gmail:grant")
    if not isinstance(raw, dict):
        return "", False
    return str(raw.get("agent") or "").strip(), bool(raw.get("only"))


def consume_return(store: TokenStore) -> dict:
    """Return and clear the chat the operator should land in after Gmail connects."""
    raw = store.get("gmail:return") or {}
    store.delete("gmail:return")
    return clean_return(raw)


def clean_return(value: object) -> dict:
    """Keep only a profile id and a session id. Nothing else rides in OAuth state."""
    if not isinstance(value, dict):
        return {}
    agent = str(value.get("agent") or "").strip()
    session = str(value.get("session") or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", agent):
        agent = ""
    if not session or len(session) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", session):
        session = ""
    if not agent and not session:
        return {}
    return {"agent": agent, "session": session}


def write_gmail_public(home: Path, status: dict) -> None:
    """Publish connection state the gateway plugin can read. Tokens stay in the store."""
    folder = Path(home) / "swarm-bot"
    folder.mkdir(parents=True, exist_ok=True)
    public = {
        "state": str(status.get("state") or "disconnected"),
        "email": str(status.get("email") or "")[:200],
        "tools": str(status.get("tools") or ""),
    }
    path = folder / "gmail-status.json"
    path.write_text(json.dumps(public) + "\n", encoding="utf-8")
    os.chmod(path, 0o644)


def account_is_connected(path: Path) -> bool:
    """True when a refresh token is stored and Google has not revoked it."""
    file_path = Path(path)
    if not file_path.is_file():
        return False
    try:
        record = account_record(TokenStore(file_path))
    except (ConnectionError, OSError):
        return False
    return bool(record.get("refresh_token")) and not record.get("needs_reconnect")


def begin_gmail(
    store: TokenStore,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    *,
    grant_agent: str = "",
    grant_only: bool = False,
    return_to: dict | None = None,
) -> str:
    """Store PKCE state and return the Google consent URL. The secret stays out of the URL."""
    client_id = (client_id or "").strip()
    client_secret = (client_secret or "").strip()
    redirect_uri = (redirect_uri or "").strip()
    if not client_id or not client_secret or not redirect_uri:
        raise ConnectionError("Gmail uses the panel Google sign-in client")
    if any(char in client_id + client_secret for char in "\r\n "):
        raise ConnectionError("Gmail uses the panel Google sign-in client")
    if not _allowed_redirect(redirect_uri):
        raise ConnectionError("Gmail connect failed")
    verifier, challenge = pkce_pair()
    state = "hg_" + _random_hex()
    url = _authorize_url(client_id, redirect_uri, state, challenge)
    if client_secret in url:
        raise ConnectionError("Gmail connect failed")
    store.delete_prefix(PENDING_PREFIX)
    store.put(
        PENDING_PREFIX + state,
        {
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "created_at": int(time.time()),
            "connection": "gmail",
            "grant_agent": (grant_agent or "").strip(),
            "grant_only": bool(grant_only and grant_agent),
            "return_to": clean_return(return_to),
        },
    )
    return url


def finish_gmail(
    store: TokenStore,
    client_id: str,
    client_secret: str,
    code: str,
    state: str,
    current_redirect: str,
    opener,
    home: Path | None = None,
) -> str:
    """Exchange the code and store tokens. Returns the account email. Raises on failure."""
    state = (state or "").strip()
    if not state.startswith("hg_") or len(state) > 80 or any(char in state for char in "\r\n"):
        raise ConnectionError("Gmail connect failed")
    pending = store.get(PENDING_PREFIX + state) or {}
    store.delete(PENDING_PREFIX + state)
    created = int(pending.get("created_at") or 0)
    redirect = str(pending.get("redirect_uri") or "")
    verifier = str(pending.get("verifier") or "")
    if not pending or not verifier or time.time() - created > STATE_TTL:
        raise ConnectionError("Gmail connect failed")
    if not redirect or redirect != (current_redirect or ""):
        raise ConnectionError("Gmail connect failed")
    if not code or len(code) > 2048 or any(char in code for char in "\r\n"):
        raise ConnectionError("Gmail connect failed")
    status, payload = _post_form(
        opener,
        TOKEN_ENDPOINT,
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
    )
    access = str(payload.get("access_token") or "")
    if status >= 400 or payload.get("error") or not access:
        raise ConnectionError("Gmail connect failed")
    if client_secret and client_secret in access:
        raise ConnectionError("Gmail connect failed")
    granted = str(payload.get("scope") or "")
    if granted and "gmail.readonly" not in granted:
        revoke_token(access, opener)
        raise ConnectionError("Gmail connect failed")
    email = _account_email(opener, access, str(payload.get("id_token") or ""))
    refresh = str(payload.get("refresh_token") or "")
    if not refresh:
        raise ConnectionError("Gmail connect failed")
    now = int(time.time())
    store.put(ACCOUNT_KEY, _record(access, refresh, payload, email, now))
    grant = str(pending.get("grant_agent") or "").strip()
    if grant:
        store.put("gmail:grant", {"agent": grant, "only": bool(pending.get("grant_only"))})
    else:
        store.delete("gmail:grant")
    back = clean_return(pending.get("return_to"))
    if back:
        store.put("gmail:return", back)
    else:
        store.delete("gmail:return")
    if home is not None:
        remove_plaintext_google_token(home)
    return email


def ensure_fresh(
    store: TokenStore,
    client_id: str,
    client_secret: str,
    opener,
    *,
    force: bool = False,
    always: bool = False,
) -> str:
    """Return a usable access token, refreshing it when it is near expiry or stale."""
    with _refresh_lock:
        return _ensure_fresh(store, client_id, client_secret, opener, force=force, always=always)


def _ensure_fresh(store: TokenStore, client_id: str, client_secret: str, opener, *, force: bool, always: bool) -> str:
    record = account_record(store)
    if not record.get("refresh_token") and not record.get("access_token"):
        raise ConnectionError("Gmail is not connected")
    if record.get("needs_reconnect") or not record.get("refresh_token"):
        raise GmailReconnect("Gmail needs to be connected again")
    now = time.time()
    expires = int(record.get("expires_at") or 0)
    refreshed_at = int(record.get("refreshed_at") or 0)
    access = str(record.get("access_token") or "")
    still_valid = bool(access) and expires - now > REFRESH_SKEW
    checked_recently = now - refreshed_at < REFRESH_INTERVAL
    if still_valid and not always and (not force or checked_recently):
        return access
    status, payload = _post_form(
        opener,
        TOKEN_ENDPOINT,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": str(record.get("refresh_token") or ""),
            "grant_type": "refresh_token",
        },
    )
    if payload.get("error") == "invalid_grant" or (status == 400 and "invalid_grant" in json.dumps(payload)):
        record["needs_reconnect"] = True
        record.pop("access_token", None)
        store.put(ACCOUNT_KEY, record)
        raise GmailReconnect("Gmail needs to be connected again")
    access = str(payload.get("access_token") or "")
    if status >= 400 or payload.get("error") or not access:
        raise ConnectionError("gmail token request failed")
    if client_secret and client_secret in access:
        raise ConnectionError("gmail token request failed")
    refresh = str(payload.get("refresh_token") or record.get("refresh_token") or "")
    email = str(record.get("email") or "")
    store.put(
        ACCOUNT_KEY,
        _record(access, refresh, payload, email, int(now), scope=str(record.get("scope") or "")),
    )
    return access


def public_status(store: TokenStore, client_id: str, client_secret: str, opener, *, refresh: bool) -> dict:
    """Status for the card. Tokens stay in the store."""
    record = account_record(store)
    email = str(record.get("email") or "")
    if not record.get("refresh_token") and not email and not record.get("needs_reconnect"):
        return {"state": "disconnected", "email": "", "gateway": GATEWAY_NOTE}
    if record.get("needs_reconnect"):
        return {"state": "reconnect", "email": email, "gateway": GATEWAY_NOTE}
    if refresh and client_id and client_secret and record.get("refresh_token"):
        try:
            ensure_fresh(store, client_id, client_secret, opener, force=True)
        except GmailReconnect:
            record = account_record(store)
            return {"state": "reconnect", "email": str(record.get("email") or email), "gateway": GATEWAY_NOTE}
        except ConnectionError:
            pass
        record = account_record(store)
        email = str(record.get("email") or email)
        if record.get("needs_reconnect"):
            return {"state": "reconnect", "email": email, "gateway": GATEWAY_NOTE}
    if not record.get("refresh_token"):
        return {"state": "reconnect" if email else "disconnected", "email": email, "gateway": GATEWAY_NOTE}
    return {"state": "connected", "email": email, "gateway": GATEWAY_NOTE}


def disconnect_gmail(store: TokenStore, opener, home: Path | None = None) -> None:
    """Revoke at Google, then delete the local tokens. A revoke failure still deletes them."""
    record = account_record(store)
    token = str(record.get("refresh_token") or record.get("access_token") or "")
    if token:
        revoke_token(token, opener)
    store.delete(ACCOUNT_KEY)
    store.delete_prefix(PENDING_PREFIX)
    if home is not None:
        remove_plaintext_google_token(home)


def revoke_token(token: str, opener) -> None:
    if not token:
        return
    request = Request(
        REVOKE_ENDPOINT,
        data=urlencode({"token": token}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with opener(request, timeout=15) as response:
            _read_cap(response, 4096)
    except (HTTPError, URLError, TimeoutError, OSError, ConnectionError):
        return


def send_telegram_button(token: str, owner_id: str, opener) -> None:
    """Private message to the owner. The URL has no token; the panel session still has to exist."""
    if not token or not str(owner_id).isdigit():
        raise ConnectionError("telegram owner is not configured")
    from hermes_swarm.telegram_topics import telegram_method

    telegram_method(
        token,
        "sendMessage",
        {
            "chat_id": int(owner_id),
            "text": "Connect Gmail to HERDZ. Open the link and sign in to the panel if it asks.",
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "Connect Gmail", "url": PUBLIC_ORIGIN + "/oauth/google/gmail/start"}]
                ]
            },
        },
        opener=opener,
    )


def _record(access: str, refresh: str, payload: dict, email: str, now: int, scope: str = "") -> dict:
    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    expires_in = max(60, min(expires_in, 86400))
    granted = str(payload.get("scope") or scope or "")
    row = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": now + expires_in,
        "refreshed_at": now,
        "email": email,
        "needs_reconnect": False,
    }
    if granted:
        row["scope"] = granted
    return row


def _authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    if not state.startswith("hg_") or not challenge:
        raise ConnectionError("Gmail connect failed")
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GMAIL_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return AUTH_ENDPOINT + "?" + query


def _allowed_redirect(redirect_uri: str) -> bool:
    if "\r" in redirect_uri or "\n" in redirect_uri or " " in redirect_uri:
        return False
    if redirect_uri.startswith("https://"):
        return True
    return redirect_uri.startswith("http://127.0.0.1") or redirect_uri.startswith("http://localhost")


def _random_hex() -> str:
    import secrets

    return secrets.token_hex(16)


def _account_email(opener, access_token: str, id_token: str) -> str:
    email = _userinfo_email(opener, access_token)
    if email:
        return email
    return _email_from_id_token(id_token)


def _userinfo_email(opener, access_token: str) -> str:
    request = Request(
        USERINFO_ENDPOINT,
        headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
        method="GET",
    )
    try:
        with opener(request, timeout=15) as response:
            raw = _read_cap(response, 8192)
            status = int(getattr(response, "status", 200) or 200)
    except Exception:
        return ""
    if status >= 400:
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict) or payload.get("email_verified") is False:
        return ""
    return _clean_email(str(payload.get("email") or ""))


def _email_from_id_token(token: str) -> str:
    parts = (token or "").split(".")
    if len(parts) != 3 or len(token) > 8000:
        return ""
    try:
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
    except (json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(payload, dict) or payload.get("email_verified") is False:
        return ""
    return _clean_email(str(payload.get("email") or ""))


def _clean_email(email: str) -> str:
    text = email.strip().lower()
    if "@" not in text or len(text) > 200 or any(char in text for char in "\r\n "):
        return ""
    return text


def _post_form(opener, url: str, fields: dict) -> tuple[int, dict]:
    request = Request(
        url,
        data=urlencode(fields).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=20) as response:
            raw = _read_cap(response, 32768)
            status = int(getattr(response, "status", 200) or 200)
    except Exception as exc:
        status = int(getattr(exc, "code", 0) or 0)
        reader = getattr(exc, "read", None)
        raw = b""
        if callable(reader):
            try:
                chunk = reader()
                raw = chunk if isinstance(chunk, bytes) else bytes(chunk)
            except Exception:
                raw = b""
        if status == 0:
            raise ConnectionError("gmail token request failed") from None
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return status, payload


def _read_cap(response, limit: int) -> bytes:
    reader = getattr(response, "read", None)
    if not callable(reader):
        return b""
    try:
        data = reader(limit + 1)
    except TypeError:
        data = reader()
    if not isinstance(data, bytes):
        data = bytes(data)
    return data[:limit]
