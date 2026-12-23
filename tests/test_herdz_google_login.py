"""Panel Google sign-in: id_token, allowlist, and the owner session."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from hermes_swarm.bot_ui import USERNAME, AgentDirectory, make_server, read_session
from hermes_swarm.herdz_google import (
    CERTS_ENDPOINT,
    TOKEN_ENDPOINT,
    HerdzLoginError,
    LoginGate,
    allowed_emails,
    authorize_url,
    client_pair,
    login_redirect_uri,
    verify_id_token,
)
from hermes_swarm.public_origin import PUBLIC_ORIGIN, TAILSCALE_ORIGIN

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PANEL_VALUE = "panel-google-" + "value"
TEST_CLIENT = "herdz-panel.apps.googleusercontent.com"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwk(key, kid: str) -> dict:
    numbers = key.public_key().public_numbers()

    def part(value: int) -> str:
        length = max(1, (value.bit_length() + 7) // 8)
        return _b64(value.to_bytes(length, "big"))

    return {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid, "n": part(numbers.n), "e": part(numbers.e)}


_JWKS = {"keys": [_jwk(_KEY, "test-key")]}


def _sign(claims: dict, key=_KEY, kid: str = "test-key", alg: str = "RS256") -> str:
    header = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing = f"{header}.{payload}".encode()
    if alg == "none":
        return f"{header}.{payload}."
    signature = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(signature)}"


def _claims(nonce: str, email: str = "diogolean@gmail.com", **extra) -> dict:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": TEST_CLIENT,
        "sub": "google-user",
        "email": email,
        "email_verified": True,
        "nonce": nonce,
        "iat": now,
        "exp": now + 300,
    }
    claims.update(extra)
    return claims


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, limit: int = -1) -> bytes:
        if limit < 0:
            return self._body
        return self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_allowlist_defaults_to_the_owner_gmail():
    assert allowed_emails(None) == {"diogolean@gmail.com"}
    assert allowed_emails("  ") == {"diogolean@gmail.com"}
    assert allowed_emails(" DiogoLean@gmail.com , other@example.com ") == {
        "diogolean@gmail.com",
        "other@example.com",
    }
    assert client_pair("", "") is None
    assert client_pair(TEST_CLIENT, "") is None
    assert client_pair("", PANEL_VALUE) is None
    assert client_pair(TEST_CLIENT, PANEL_VALUE) == (TEST_CLIENT, PANEL_VALUE)


def test_redirect_uris_follow_the_public_hosts():
    public = login_redirect_uri({"Host": "herdz.diogolean.com", "X-Forwarded-Proto": "http"})
    tail = login_redirect_uri({"X-Forwarded-Host": "hermes-swarm.tail4bd83a.ts.net", "X-Forwarded-Proto": "https"})
    local = login_redirect_uri({"Host": "127.0.0.1:9120", "X-Forwarded-Proto": "https"})
    assert public == PUBLIC_ORIGIN + "/oauth/google/callback"
    assert tail == TAILSCALE_ORIGIN + "/oauth/google/callback"
    assert local == "https://127.0.0.1:9120/oauth/google/callback"
    try:
        login_redirect_uri({"Host": "evil.example", "X-Forwarded-Proto": "https"})
    except HerdzLoginError:
        refused = True
    else:
        refused = False
    assert refused


def test_id_token_requires_verified_allowlisted_email():
    good = _sign(_claims("nonce-1", "DiogoLean@gmail.com"))
    email = verify_id_token(
        good,
        client_id=TEST_CLIENT,
        nonce="nonce-1",
        jwks=_JWKS,
        allowed=allowed_emails(""),
    )
    assert email == "diogolean@gmail.com"
    listed = verify_id_token(
        _sign(_claims("nonce-2", "other@example.com")),
        client_id=TEST_CLIENT,
        nonce="nonce-2",
        jwks=_JWKS,
        allowed=allowed_emails("other@example.com"),
    )
    assert listed == "other@example.com"
    rejected = [
        _claims("nonce-1", email_verified=False),
        _claims("nonce-1", email_verified="false"),
        _claims("other-nonce"),
        _claims("nonce-1", aud="other-client"),
        _claims("nonce-1", iss="https://evil.example"),
        _claims("nonce-1", exp=int(time.time()) - 600),
        _claims("nonce-1", email="stranger@example.com"),
    ]
    for claims in rejected:
        try:
            verify_id_token(_sign(claims), client_id=TEST_CLIENT, nonce="nonce-1", jwks=_JWKS, allowed=allowed_emails(""))
        except HerdzLoginError:
            continue
        raise AssertionError(claims)
    try:
        verify_id_token(_sign(_claims("nonce-1"), key=_OTHER), client_id=TEST_CLIENT, nonce="nonce-1", jwks=_JWKS, allowed=allowed_emails(""))
    except HerdzLoginError:
        bad_sig = True
    else:
        bad_sig = False
    assert bad_sig
    try:
        verify_id_token(_sign(_claims("nonce-1"), alg="none"), client_id=TEST_CLIENT, nonce="nonce-1", jwks=_JWKS, allowed=allowed_emails(""))
    except HerdzLoginError:
        unsigned = True
    else:
        unsigned = False
    assert unsigned


def test_login_limiter_locks_and_clears():
    clock = {"now": 1_000.0}
    gate = LoginGate(limit=2, window=100, lockout=50, now=lambda: clock["now"])
    assert gate.allowed("1.2.3.4")
    gate.fail("1.2.3.4")
    assert gate.allowed("1.2.3.4")
    gate.succeed("1.2.3.4")
    gate.fail("1.2.3.4")
    gate.fail("1.2.3.4")
    assert not gate.allowed("1.2.3.4")
    assert gate.allowed("5.6.7.8")
    clock["now"] += 51
    assert gate.allowed("1.2.3.4")


def _start(tmp_path: Path, values, opener=None, limit: int = 8):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path / "home")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=directory.hermes_home,
        secret_values=values,
        urlopen=opener,
    )
    server.RequestHandlerClass.login_gate = LoginGate(limit=limit, lockout=60)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _http(port: int, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    payload = response.read()
    found = {name.lower(): value for name, value in response.getheaders()}
    conn.close()
    return response.status, payload, found


def _values(name: str) -> str:
    if name == "HERDZ_GOOGLE_CLIENT_SECRET":
        return PANEL_VALUE
    if name == "HERDZ_GOOGLE_CLIENT_ID":
        return TEST_CLIENT
    if name == "HERDZ_ALLOWED_EMAILS":
        return ""
    return ""


def test_google_button_is_hidden_until_the_secret_exists(tmp_path: Path):
    server, port = _start(tmp_path, lambda _name: "")
    try:
        status, page, _headers = _http(port, "GET", "/")
        text = page.decode()
        assert status == 200
        assert 'href="/oauth/google/start" hidden' in text
        assert "Cloudflare" not in text.split('id="app"', 1)[0]
        status, _body, _headers = _http(port, "GET", "/oauth/google/start")
        assert status == 404
    finally:
        server.shutdown()
    shown, shown_port = _start(tmp_path / "shown", _values)
    try:
        _status, page, _headers = _http(shown_port, "GET", "/")
        text = page.decode()
        assert 'href="/oauth/google/start"' in text
        assert 'href="/oauth/google/start" hidden' not in text
        assert "Sign in with Google" in text
        assert PANEL_VALUE not in text
        assert ">Enter</button>" in text
        assert "Log in" in text
    finally:
        shown.shutdown()


def test_google_login_maps_to_the_owner_session(tmp_path: Path):
    box: dict[str, str | bool] = {"email": "diogolean@gmail.com", "verified": True, "nonce": "", "challenge": ""}

    def opener(request, timeout=20):
        del timeout
        if request.full_url.startswith(TOKEN_ENDPOINT):
            form = parse_qs(request.data.decode())
            assert form["client_secret"][0] == PANEL_VALUE
            assert form["redirect_uri"][0] == PUBLIC_ORIGIN + "/oauth/google/callback"
            assert form["code"][0] == "auth-code"
            verifier = form["code_verifier"][0]
            challenge = _b64(hashlib.sha256(verifier.encode()).digest())
            assert challenge == box["challenge"]
            assert PANEL_VALUE not in request.full_url
            claims = _claims(str(box["nonce"]), str(box["email"]), email_verified=box["verified"])
            token = _sign(claims)
            return _Response(json.dumps({"id_token": token, "access_token": "unused"}).encode())
        if request.full_url.startswith(CERTS_ENDPOINT):
            return _Response(json.dumps(_JWKS).encode())
        raise AssertionError(request.full_url)

    server, port = _start(tmp_path, _values, opener)
    headers = {"Host": "herdz.diogolean.com", "X-Forwarded-Proto": "https"}
    try:
        status, _body, started = _http(port, "GET", "/oauth/google/start", headers)
        assert status == 302
        location = started["location"]
        assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert PANEL_VALUE not in location
        query = parse_qs(urlparse(location).query)
        assert query["client_id"][0] == TEST_CLIENT
        assert query["redirect_uri"][0] == PUBLIC_ORIGIN + "/oauth/google/callback"
        assert query["state"][0].startswith("hl_")
        assert query["nonce"][0]
        assert query["code_challenge_method"][0] == "S256"
        assert query["scope"][0] == "openid email"
        box["nonce"] = query["nonce"][0]
        box["challenge"] = query["code_challenge"][0]
        status, _body, done = _http(
            port,
            "GET",
            "/oauth/google/callback?code=auth-code&state=" + query["state"][0],
            headers,
        )
        assert status == 302
        assert done["location"] == "/?login=ok"
        cookie = done["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie
        assert "Secure" in cookie
        assert "Max-Age=2592000" in cookie
        assert PANEL_VALUE not in cookie
        token = cookie.split(";", 1)[0].split("=", 1)[1]
        assert read_session(b"session-secret", token) == USERNAME
        status, body, _headers = _http(port, "GET", "/api/agents", {"Cookie": "hsb=" + token})
        assert status == 200
        assert any(agent["id"] == "general" for agent in json.loads(body)["agents"])
        status, _body, again = _http(
            port,
            "GET",
            "/oauth/google/callback?code=auth-code&state=" + query["state"][0],
            headers,
        )
        assert status == 302
        assert again["location"] == "/?login=failed"
        assert "set-cookie" not in again
        box["email"] = "stranger@example.com"
        status, _body, second = _http(port, "GET", "/oauth/google/start", headers)
        query = parse_qs(urlparse(second["location"]).query)
        box["nonce"] = query["nonce"][0]
        box["challenge"] = query["code_challenge"][0]
        status, _body, denied = _http(
            port,
            "GET",
            "/oauth/google/callback?code=auth-code&state=" + query["state"][0],
            headers,
        )
        assert denied["location"] == "/?login=failed"
        box["email"] = "diogolean@gmail.com"
        box["verified"] = False
        status, _body, third = _http(port, "GET", "/oauth/google/start", headers)
        query = parse_qs(urlparse(third["location"]).query)
        box["nonce"] = query["nonce"][0]
        box["challenge"] = query["code_challenge"][0]
        status, _body, unverified = _http(
            port,
            "GET",
            "/oauth/google/callback?code=auth-code&state=" + query["state"][0],
            headers,
        )
        assert unverified["location"] == "/?login=failed"
        status, page, _headers = _http(port, "GET", "/oauth/google/callback?code=auth-code&state=state-1")
        assert status == 200
        assert b"Google ligado" not in page
        status, _body, evil = _http(port, "GET", "/oauth/google/start", {"Host": "evil.example", "X-Forwarded-Proto": "https"})
        assert status == 302
        assert evil["location"] == "/?login=failed"
        assert "accounts.google.com" not in evil["location"]
    finally:
        server.shutdown()


def test_password_lockout_and_session_on_panel_routes(tmp_path: Path):
    server, port = _start(tmp_path, lambda _name: "", limit=2)
    try:
        bad = json.dumps({"username": "diogo", "password": "nope"}).encode()
        for _ in range(2):
            status, body, _headers = _http(port, "POST", "/api/login", {"Content-Type": "application/json"}, bad)
            assert status == 401
            assert b"sign in failed" in body
        good = json.dumps({"username": "diogo", "password": "ui-pass"}).encode()
        status, body, headers = _http(port, "POST", "/api/login", {"Content-Type": "application/json"}, good)
        assert status == 429
        assert headers.get("retry-after")
        assert b"ui-pass" not in body
        status, body, _headers = _http(port, "GET", "/api/settings")
        assert status == 401
        status, body, _headers = _http(port, "POST", "/api/chat", {"Content-Type": "application/json"}, b"{}")
        assert status == 400
        assert b"sign in required" in body
        status, body, _headers = _http(port, "GET", "/avatars/developer.png")
        assert status == 401
        status, body, _headers = _http(port, "GET", "/app.css")
        assert status == 200
        assert b"login-google" in body
        status, _body, headers = _http(port, "GET", "/mcp")
        assert status == 401
        assert "Bearer" in (headers.get("www-authenticate") or "")
    finally:
        server.shutdown()


def test_authorize_url_omits_the_secret():
    url = authorize_url(TEST_CLIENT, PUBLIC_ORIGIN + "/oauth/google/callback", "hl_state", "nonce", "challenge")
    assert PANEL_VALUE not in url
    assert "code_challenge=challenge" in url
    assert "nonce=nonce" in url
