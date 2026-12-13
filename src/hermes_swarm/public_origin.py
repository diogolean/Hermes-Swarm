"""Origin, cookie, and CORS rules for the loopback panel behind a TLS proxy.

The process binds 127.0.0.1. Tailscale Serve and cloudflared are the only
proxies that should reach it. Public hosts are an allowlist, so a forged Host
header cannot become a redirect or a CORS origin.
"""

from __future__ import annotations

import json
import re

PUBLIC_HOST = "herdz.diogolean.com"
TAILSCALE_HOST = "hermes-swarm.tail4bd83a.ts.net"
PUBLIC_ORIGIN = "https://herdz.diogolean.com"
TAILSCALE_ORIGIN = "https://hermes-swarm.tail4bd83a.ts.net:8443"
SESSION_MAX_AGE = 30 * 24 * 60 * 60

_LOCAL = {"127.0.0.1", "localhost"}
_ALLOWED = {PUBLIC_HOST, TAILSCALE_HOST, *_LOCAL}
_LOOPBACK_ORIGIN = re.compile(r"http://(127\.0\.0\.1|localhost)(:\d+)?\Z")
_TAILSCALE_ORIGIN = re.compile(r"https://hermes-swarm\.tail4bd83a\.ts\.net(:8443)?\Z")


def _hostname(host: str) -> str:
    text = (host or "").strip().lower()
    if not text or text.startswith("["):
        return ""
    return text.split(":", 1)[0]


def _forwarded_host(headers) -> str:
    raw = headers.get("X-Forwarded-Host") or headers.get("Host") or ""
    return raw.split(",")[0].strip()


def _forwarded_proto(headers) -> str:
    raw = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if raw in {"http", "https"}:
        return raw
    visitor = headers.get("CF-Visitor") or ""
    if not visitor:
        return ""
    try:
        payload = json.loads(visitor)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    scheme = str(payload.get("scheme") or "").lower()
    return scheme if scheme in {"http", "https"} else ""


def request_origin(headers) -> str:
    """Absolute origin for redirects and displayed URLs. Unknown hosts stay local."""
    host = _forwarded_host(headers)
    name = _hostname(host)
    if name not in _ALLOWED:
        return "http://127.0.0.1:9120"
    if name == PUBLIC_HOST:
        return PUBLIC_ORIGIN
    if name == TAILSCALE_HOST:
        lowered = host.lower()
        if lowered.endswith(":8443") or ":8443" in lowered:
            return TAILSCALE_ORIGIN
        return f"https://{TAILSCALE_HOST}"
    proto = _forwarded_proto(headers) or "http"
    return f"{proto}://{host}"


def request_is_https(headers) -> bool:
    if request_origin(headers).startswith("https://"):
        return True
    return _forwarded_proto(headers) == "https"


def allowed_browser_origin(origin: str) -> str:
    text = (origin or "").strip()
    if text in {PUBLIC_ORIGIN, TAILSCALE_ORIGIN}:
        return text
    if _TAILSCALE_ORIGIN.fullmatch(text):
        return text
    if _LOOPBACK_ORIGIN.fullmatch(text):
        return text
    return ""


def cors_headers(origin: str) -> dict[str, str]:
    allowed = allowed_browser_origin(origin)
    if not allowed:
        return {}
    return {
        "Access-Control-Allow-Origin": allowed,
        "Vary": "Origin",
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": (
            "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID"
        ),
        "Access-Control-Max-Age": "600",
    }


def session_cookie(token: str, *, https: bool, clear: bool = False) -> str:
    parts = [
        "hsb=" if clear else f"hsb={token}",
        "HttpOnly",
        "SameSite=Lax",
        "Path=/",
        "Max-Age=0" if clear else f"Max-Age={SESSION_MAX_AGE}",
    ]
    if https:
        parts.append("Secure")
    return "; ".join(parts)


def login_redirect_uri(headers) -> str:
    """Panel Google callback. Public and Tailscale hosts use one fixed HTTPS URI each."""
    host = _forwarded_host(headers)
    name = _hostname(host)
    if name not in _ALLOWED:
        return ""
    path = "/oauth/google/callback"
    if name == PUBLIC_HOST:
        return PUBLIC_ORIGIN + path
    if name == TAILSCALE_HOST:
        return TAILSCALE_ORIGIN + path
    proto = _forwarded_proto(headers) or "http"
    return f"{proto}://{host}{path}"


def oauth_redirect(headers, configured: str = "") -> str:
    """DCR callback on the host the browser actually used. Google Desktop stays loopback."""
    if configured:
        return configured
    origin = request_origin(headers)
    if origin in {PUBLIC_ORIGIN, TAILSCALE_ORIGIN} or _TAILSCALE_ORIGIN.fullmatch(origin):
        return origin + "/oauth/callback"
    return TAILSCALE_ORIGIN + "/oauth/callback"
