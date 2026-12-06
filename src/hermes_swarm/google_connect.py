"""Native Google OAuth for Gmail, Calendar, and Drive.

One web client covers all three. The client secret never enters the authorize URL.
"""

from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from hermes_swarm.connections import ConnectionError

GOOGLE_REDIRECT = "https://hermes-swarm.tail4bd83a.ts.net:8443/oauth/google/callback"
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
