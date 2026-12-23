"""Google sign-in for the HERDZ panel.

The Web client id and secret are read from the environment (or the gitignored
Hermes env file). The secret is never logged. A missing id or secret hides the button.
Allowlisted, verified Google accounts receive the same owner session as the
username and password form.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

from hermes_swarm.public_origin import login_redirect_uri as _login_redirect_uri

DEFAULT_ALLOWED_EMAIL = "diogolean@gmail.com"
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
CERTS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
_SKEW = 120


class HerdzLoginError(Exception):
    """Google sign-in did not produce an owner session."""


def allowed_emails(raw: str | None) -> frozenset[str]:
    """Comma-separated allowlist. Blank uses the owner Gmail."""
    text = (raw or "").strip()
    if not text:
        text = DEFAULT_ALLOWED_EMAIL
    return frozenset(part.strip().lower() for part in text.split(",") if part.strip())


def client_pair(client_id: str, client_secret: str) -> tuple[str, str] | None:
    """Web client id and secret. Missing secret disables the button."""
    secret = (client_secret or "").strip()
    cid = (client_id or "").strip()
    if not secret or not cid or any(char in secret + cid for char in "\r\n "):
        return None
    return cid, secret


def login_redirect_uri(headers) -> str:
    """Callback on the host the browser used. Unknown hosts are refused."""
    uri = _login_redirect_uri(headers)
    if not uri:
        raise HerdzLoginError("google sign-in failed")
    return uri


def client_key(headers, peer: str) -> str:
    """Real client address from the trusted loopback proxy, else the peer."""
    for name in ("CF-Connecting-IP", "X-Forwarded-For"):
        part = (headers.get(name) or "").split(",")[0].strip()
        if part and len(part) <= 80 and "\n" not in part and "\r" not in part:
            return part
    return (peer or "local")[:80]


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, _b64url(digest)


def authorize_url(client_id: str, redirect_uri: str, state: str, nonce: str, challenge: str) -> str:
    if not client_id or not redirect_uri or not state.startswith("hl_") or not nonce or not challenge:
        raise HerdzLoginError("google sign-in failed")
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
    )
    return AUTH_ENDPOINT + "?" + query


def _read_limited(response, limit: int) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise HerdzLoginError("google sign-in failed")
    return data


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "")
    return text


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    verifier: str,
    redirect_uri: str,
    opener,
    *,
    timeout: float = 20,
) -> str:
    """Return the id_token. The secret is not included in errors."""
    if not client_id or not client_secret or not code or not verifier or not redirect_uri:
        raise HerdzLoginError("google sign-in failed")
    if len(code) > 2048 or any(char in code for char in "\r\n"):
        raise HerdzLoginError("google sign-in failed")
    request = Request(
        TOKEN_ENDPOINT,
        data=urlencode(
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            }
        ).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            raw = _read_limited(response, 32768)
    except HerdzLoginError:
        raise
    except Exception as exc:
        raise HerdzLoginError("google sign-in failed") from _scrubbed(exc, client_secret)
    text = _scrub(raw.decode("utf-8", "replace"), client_secret)
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    token = str(payload.get("id_token") or "") if isinstance(payload, dict) else ""
    if not token or client_secret in token:
        raise HerdzLoginError("google sign-in failed")
    return token


def _scrubbed(exc: Exception, secret: str) -> Exception:
    text = _scrub(str(exc), secret)
    if text == str(exc):
        return exc
    return HerdzLoginError("google sign-in failed")


def fetch_jwks(opener, *, timeout: float = 10) -> dict:
    request = Request(CERTS_ENDPOINT, method="GET")
    try:
        with opener(request, timeout=timeout) as response:
            raw = _read_limited(response, 65536)
    except HerdzLoginError:
        raise
    except Exception as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
        raise HerdzLoginError("google sign-in failed")
    return payload


def _jwt_parts(token: str) -> tuple[dict, dict, bytes, bytes]:
    if not token or len(token) > 8000 or token.count(".") != 2:
        raise HerdzLoginError("google sign-in failed")
    header_text, payload_text, sig_text = token.split(".")
    try:
        header = json.loads(_b64url_decode(header_text))
        payload = json.loads(_b64url_decode(payload_text))
        signature = _b64url_decode(sig_text)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise HerdzLoginError("google sign-in failed")
    signing = f"{header_text}.{payload_text}".encode("ascii")
    return header, payload, signature, signing


def jwt_kid(token: str) -> str:
    header, _payload, _sig, _signing = _jwt_parts(token)
    if header.get("alg") != "RS256":
        raise HerdzLoginError("google sign-in failed")
    kid = str(header.get("kid") or "")
    if not kid:
        raise HerdzLoginError("google sign-in failed")
    return kid


def _rsa_key(jwk: dict):
    if jwk.get("kty") != "RSA":
        raise HerdzLoginError("google sign-in failed")
    if jwk.get("alg") not in {None, "RS256"} or jwk.get("use") not in {None, "sig"}:
        raise HerdzLoginError("google sign-in failed")
    try:
        modulus = int.from_bytes(_b64url_decode(str(jwk.get("n") or "")), "big")
        exponent = int.from_bytes(_b64url_decode(str(jwk.get("e") or "")), "big")
    except (ValueError, TypeError) as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    if modulus.bit_length() < 2048 or modulus.bit_length() > 8192:
        raise HerdzLoginError("google sign-in failed")
    if exponent < 3 or exponent.bit_length() > 32:
        raise HerdzLoginError("google sign-in failed")
    return RSAPublicNumbers(exponent, modulus).public_key()


def _same(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def verify_id_token(
    token: str,
    *,
    client_id: str,
    nonce: str,
    jwks: dict,
    allowed: frozenset[str],
    now: int | None = None,
) -> str:
    """Return the allowlisted email, or raise. The caller maps it to the owner."""
    header, payload, signature, signing = _jwt_parts(token)
    if header.get("alg") != "RS256":
        raise HerdzLoginError("google sign-in failed")
    kid = str(header.get("kid") or "")
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    match = next((item for item in keys or [] if isinstance(item, dict) and item.get("kid") == kid), None)
    if match is None:
        raise HerdzLoginError("google sign-in failed")
    key = _rsa_key(match)
    try:
        key.verify(signature, signing, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    current = int(time.time() if now is None else now)
    try:
        expires = int(payload["exp"])
        issued = int(payload["iat"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HerdzLoginError("google sign-in failed") from exc
    if expires < current - _SKEW or issued > current + _SKEW:
        raise HerdzLoginError("google sign-in failed")
    issuer = str(payload.get("iss") or "")
    if issuer not in ISSUERS:
        raise HerdzLoginError("google sign-in failed")
    audience = payload.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if client_id not in [str(item) for item in audiences]:
        raise HerdzLoginError("google sign-in failed")
    azp = payload.get("azp")
    if azp is not None and str(azp) != client_id:
        raise HerdzLoginError("google sign-in failed")
    if not _same(str(payload.get("nonce") or ""), nonce):
        raise HerdzLoginError("google sign-in failed")
    verified = payload.get("email_verified")
    if verified is not True and verified != "true":
        raise HerdzLoginError("google sign-in failed")
    email = str(payload.get("email") or "").strip().lower()
    if not email or any(char in email for char in "\r\n ") or email not in allowed:
        raise HerdzLoginError("google sign-in failed")
    return email


class LoginGate:
    """Pending Google logins and a small password/Google failure lockout."""

    def __init__(
        self,
        *,
        limit: int = 8,
        window: int = 900,
        lockout: int = 900,
        ttl: int = 600,
        max_pending: int = 32,
        now=None,
    ) -> None:
        self.limit = limit
        self.window = window
        self.lockout = lockout
        self.ttl = ttl
        self.max_pending = max_pending
        self._now = now or time.time
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}
        self._until: dict[str, float] = {}
        self._pending: dict[str, dict] = {}
        self._jwks: dict | None = None
        self._jwks_at = 0.0

    def allowed(self, key: str) -> bool:
        now = self._now()
        with self._lock:
            return now >= self._until.get(key, 0)

    def fail(self, key: str) -> None:
        now = self._now()
        with self._lock:
            recent = [stamp for stamp in self._fails.get(key, []) if now - stamp < self.window]
            recent.append(now)
            if len(recent) >= self.limit:
                self._until[key] = now + self.lockout
                self._fails.pop(key, None)
                return
            self._fails[key] = recent

    def succeed(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)
            self._until.pop(key, None)

    def _purge(self, now: float) -> None:
        stale = [key for key, item in self._pending.items() if item["expires"] <= now]
        for key in stale:
            del self._pending[key]

    def begin(self, redirect_uri: str) -> dict | None:
        verifier, challenge = _pkce()
        state = "hl_" + secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(24)
        now = self._now()
        with self._lock:
            self._purge(now)
            if len(self._pending) >= self.max_pending:
                return None
            self._pending[state] = {
                "verifier": verifier,
                "nonce": nonce,
                "redirect_uri": redirect_uri,
                "expires": now + self.ttl,
            }
        return {"state": state, "nonce": nonce, "challenge": challenge}

    def pop(self, state: str) -> dict | None:
        if not state.startswith("hl_"):
            return None
        now = self._now()
        with self._lock:
            self._purge(now)
            return self._pending.pop(state, None)

    def certs(self, opener, token: str) -> dict:
        kid = jwt_kid(token)
        now = time.time()
        with self._lock:
            cached = self._jwks
            fresh = cached is not None and now - self._jwks_at < 3600 and _kid_present(cached, kid)
        if fresh and cached is not None:
            return cached
        fetched = fetch_jwks(opener)
        with self._lock:
            self._jwks = fetched
            self._jwks_at = time.time()
        return fetched


def _kid_present(jwks: dict, kid: str) -> bool:
    keys = jwks.get("keys")
    return isinstance(keys, list) and any(isinstance(item, dict) and item.get("kid") == kid for item in keys)
