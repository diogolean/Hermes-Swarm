"""Native Google OAuth for Gmail, Calendar, and Drive.

One Desktop client covers all three. Google's installed-app flow only redirects
to a loopback address, so the URI is not registered on the consent screen.
The client secret never enters the authorize URL.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request

from hermes_swarm.connections import ConnectionError

# Desktop clients accept http://127.0.0.1 on any port. This port is fixed so the
# pasted redirect matches the authorize request.
GOOGLE_REDIRECT = "http://127.0.0.1:53682/oauth/google/callback"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = {
    "gmail": (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.modify",
    ),
    "calendar": (
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events.freebusy",
        "https://www.googleapis.com/auth/calendar.events.readonly",
        "https://www.googleapis.com/auth/calendar.events",
    ),
    "drive": (
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    ),
}


def authorize_url(client_id: str, app: str, state: str, challenge: str) -> str:
    scopes = SCOPES.get(app)
    if not scopes or not client_id.strip() or any(char in client_id for char in "\n\r "):
        raise ConnectionError("google oauth client is not configured")
    if not state or not challenge:
        raise ConnectionError("google oauth client is not configured")
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": GOOGLE_REDIRECT,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return GOOGLE_AUTH + "?" + query


def loopback_grant(redirected: str) -> tuple[str, str]:
    """Read code and state from a Desktop redirect. Other hosts are refused."""
    parsed = urlparse(redirected.strip())
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ConnectionError("google oauth failed")
    if parsed.path != "/oauth/google/callback":
        raise ConnectionError("google oauth failed")
    query = parse_qs(parsed.query)
    code = (query.get("code") or [""])[0]
    state = (query.get("state") or [""])[0]
    if not code or not state or "\n" in code or "\r" in code:
        raise ConnectionError("google oauth failed")
    return code, state


def client_file(home: Path) -> Path:
    return home / "secrets" / "google-client.json"


def save_google_client(path: Path, raw: str) -> None:
    """Store a Desktop client JSON. The caller does not return or log it."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConnectionError("google oauth client is not configured") from exc
    block = payload.get("installed") if isinstance(payload, dict) else None
    if not isinstance(block, dict):
        raise ConnectionError("google oauth client is not configured")
    client_id = str(block.get("client_id") or "").strip()
    client_secret = str(block.get("client_secret") or "").strip()
    if not client_id or not client_secret or any(char in client_id + client_secret for char in "\n\r"):
        raise ConnectionError("google oauth client is not configured")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"installed": {"client_id": client_id, "client_secret": client_secret}}) + "\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def load_google_client(client_file: Path, values) -> tuple[str, str]:
    """Desktop client from the downloaded JSON, or from the two secret names."""
    if client_file.is_file():
        try:
            payload = json.loads(client_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConnectionError("google oauth client is not configured") from exc
        block = payload.get("installed") or payload.get("web") or payload
        if isinstance(block, dict):
            client_id = str(block.get("client_id") or "").strip()
            client_secret = str(block.get("client_secret") or "").strip()
            if client_id and client_secret:
                return client_id, client_secret
    client_id = str(values("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    client_secret = str(values("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    return client_id, client_secret


def write_hermes_token(home: Path, client_id: str, client_secret: str, access_token: str, refresh_token: str) -> None:
    """Store the Hermes authorized-user file. The caller does not print it."""
    if not client_id or not client_secret or not access_token:
        raise ConnectionError("google oauth failed")
    path = home / "google_token.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "token": access_token,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def exchange_code(client_id: str, client_secret: str, code: str, verifier: str, opener, *, timeout: float = 20) -> dict[str, str]:
    """Swap the redirect code for tokens. The caller stores them encrypted and does not return them."""
    if not client_id or not client_secret or not code or not verifier:
        raise ConnectionError("google oauth client is not configured")
    request = Request(
        GOOGLE_TOKEN_URL,
        data=urlencode(
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": GOOGLE_REDIRECT,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            }
        ).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        text = str(exc).replace(client_secret, "").replace(code, "")
        raise ConnectionError(text[:80] or "google oauth failed") from None
    if client_secret in raw:
        raw = raw.replace(client_secret, "")
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ConnectionError("google oauth failed") from exc
    access = str(payload.get("access_token") or "") if isinstance(payload, dict) else ""
    if not access:
        raise ConnectionError("google oauth failed")
    return {"access_token": access, "refresh_token": str(payload.get("refresh_token") or "")}
