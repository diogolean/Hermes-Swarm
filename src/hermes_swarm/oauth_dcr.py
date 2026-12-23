"""OAuth 2.1 with PKCE and dynamic client registration for a remote MCP URL.

Tokens are encrypted on disk. They are not written to the catalog, git, or logs.
When the server offers no OAuth metadata, the caller falls back to a bearer token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlparse
from urllib.request import Request

from cryptography.fernet import Fernet, InvalidToken

from hermes_swarm.connections import ConnectionError
from hermes_swarm.secret_files import create_secret_exclusive, tighten_secret_file, write_secret_bytes


@dataclass(frozen=True)
class AuthServer:
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    resource: str
    scopes: tuple[str, ...]


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def discover_oauth(mcp_url: str, opener: Callable, *, timeout: float = 15) -> AuthServer | None:
    """Return the authorization server, or None when the MCP server offers no OAuth."""
    origin = _origin(mcp_url)
    metadata_url = ""
    status, headers, _body = _fetch(opener, mcp_url, timeout)
    if status == 401:
        metadata_url = _resource_metadata(headers.get("WWW-Authenticate", ""))
    if not metadata_url:
        metadata_url = origin + "/.well-known/oauth-protected-resource"
    resource_status, _headers, resource_body = _fetch(opener, metadata_url, timeout)
    resource = resource_body if resource_status == 200 else {}
    issuers = resource.get("authorization_servers") if isinstance(resource, dict) else None
    issuer = issuers[0] if isinstance(issuers, list) and issuers else origin
    auth_status, _headers, auth_body = _fetch(opener, str(issuer).rstrip("/") + "/.well-known/oauth-authorization-server", timeout)
    if auth_status != 200 or not isinstance(auth_body, dict):
        return None
    authorization = str(auth_body.get("authorization_endpoint") or "")
    token = str(auth_body.get("token_endpoint") or "")
    if not authorization.startswith("https://") or not token.startswith("https://"):
        return None
    scopes = tuple(str(item) for item in resource.get("scopes_supported", []) if isinstance(item, str)) if isinstance(resource, dict) else ()
    return AuthServer(
        authorization_endpoint=authorization,
        token_endpoint=token,
        registration_endpoint=str(auth_body.get("registration_endpoint") or ""),
        resource=str(resource.get("resource") or mcp_url) if isinstance(resource, dict) else mcp_url,
        scopes=scopes,
    )


def register_client(server: AuthServer, redirect_uri: str, opener: Callable, *, timeout: float = 15) -> str:
    if not server.registration_endpoint.startswith("https://"):
        raise ConnectionError("this server has no dynamic client registration")
    body = {
        "client_name": "Hermes Swarm",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    payload = _json_post(opener, server.registration_endpoint, body, timeout)
    client_id = str(payload.get("client_id") or "")
    if not client_id:
        raise ConnectionError("dynamic registration did not return a client id")
    return client_id


def authorization_url(server: AuthServer, client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": server.resource,
    }
    if server.scopes:
        query["scope"] = " ".join(server.scopes)
    return server.authorization_endpoint + "?" + urlencode(query)


def exchange_code(server: AuthServer, client_id: str, redirect_uri: str, code: str, verifier: str, opener: Callable, *, timeout: float = 15) -> dict[str, str]:
    payload = _json_post(
        opener,
        server.token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "resource": server.resource,
        },
        timeout,
    )
    access = str(payload.get("access_token") or "")
    if not access:
        raise ConnectionError("the token endpoint did not return an access token")
    return {
        "access_token": access,
        "refresh_token": str(payload.get("refresh_token") or ""),
        "token_endpoint": server.token_endpoint,
        "client_id": client_id,
        "resource": server.resource,
    }


class TokenStore:
    """Fernet blob. Mode 600. The catalog never receives these values."""

    def __init__(self, path: Path, key_path: Path | None = None) -> None:
        self.path = path
        self.key_path = key_path or path.with_suffix(".key")
        self._lock = threading.Lock()
        self._fernet = Fernet(self._key())

    def put(self, name: str, value: dict) -> None:
        with self._lock:
            data = self._read()
            data[name] = value
            self._write(data)

    def get(self, name: str) -> dict | None:
        with self._lock:
            value = self._read().get(name)
        return value if isinstance(value, dict) else None

    def delete(self, name: str) -> None:
        with self._lock:
            data = self._read()
            if name not in data:
                return
            del data[name]
            self._write(data)

    def delete_prefix(self, prefix: str) -> None:
        with self._lock:
            data = self._read()
            keys = [key for key in data if str(key).startswith(prefix)]
            if not keys:
                return
            for key in keys:
                del data[key]
            self._write(data)

    def _key(self) -> bytes:
        if self.key_path.is_file():
            tighten_secret_file(self.key_path)
            return self.key_path.read_bytes().strip()
        raw = Fernet.generate_key()
        if not create_secret_exclusive(self.key_path, raw + b"\n"):
            tighten_secret_file(self.key_path)
            return self.key_path.read_bytes().strip()
        return raw

    def _read(self) -> dict:
        if not self.path.is_file():
            return {}
        tighten_secret_file(self.path)
        try:
            raw = self._fernet.decrypt(self.path.read_bytes())
        except InvalidToken as exc:
            raise ConnectionError("connection token store cannot be read") from exc
        payload = json.loads(raw.decode())
        return payload if isinstance(payload, dict) else {}

    def _write(self, data: dict) -> None:
        write_secret_bytes(self.path, self._fernet.encrypt(json.dumps(data).encode()))


def _origin(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ConnectionError("remote connections use an https URL")
    return f"https://{parsed.hostname}"


def _resource_metadata(header: str) -> str:
    marker = 'resource_metadata="'
    start = header.find(marker)
    if start < 0:
        return ""
    rest = header[start + len(marker) :]
    end = rest.find('"')
    value = rest[:end] if end >= 0 else ""
    return value if value.startswith("https://") else ""


def _fetch(opener: Callable, url: str, timeout: float) -> tuple[int, dict[str, str], dict]:
    request = Request(url, method="GET")
    try:
        with opener(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            headers = {key: value for key, value in getattr(response, "headers", {}).items()}
            raw = response.read().decode("utf-8", "replace")
    except Exception as exc:
        status = int(getattr(exc, "code", 0) or 0)
        headers = {key: value for key, value in getattr(getattr(exc, "headers", {}), "items", lambda: [])()}
        reader = getattr(exc, "read", None)
        raw = reader().decode("utf-8", "replace") if callable(reader) else ""
        if status == 0:
            return 0, {}, {}
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        body = {}
    return status, headers, body if isinstance(body, dict) else {}


def _json_post(opener: Callable, url: str, body: dict, timeout: float) -> dict:
    request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except Exception as exc:
        raise ConnectionError("OAuth request failed") from exc
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ConnectionError("OAuth returned an unreadable response") from exc
    if not isinstance(payload, dict):
        raise ConnectionError("OAuth returned an unreadable response")
    return payload
