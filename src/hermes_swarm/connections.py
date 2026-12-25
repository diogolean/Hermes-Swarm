"""Connection catalog for Hermes Swarm Bot.

Definitions and approval decisions live on the host. Secret values never
enter this file, the catalog JSON, or an API body.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

SANDBOX_ROOT = "/srv/hermes/sandbox"
APPROVAL_TIMEOUT = timedelta(minutes=5)
DEVELOPMENT = "development"
GOOGLE_SECRETS = ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET")
GITHUB_SECRETS = ("GITHUB_PAT",)
TELEGRAM_SECRETS = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH")
_SLUG = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,40}$")
_PIN = re.compile(r"(@[0-9][0-9A-Za-z._-]*|==[0-9][0-9A-Za-z._+-]*)$")
_DESTRUCTIVE = frozenset(
    {"send", "delete", "publish", "remove", "merge", "deploy", "trash", "drop", "write", "unlink", "forward"}
)
_SECRET_KEYS = frozenset(
    {"token", "secret", "password", "api_key", "apikey", "authorization", "session", "hash"}
)
_FORBIDDEN_PATH = ("omini", "/srv/hermes/secrets", "docker.sock")


class ConnectionError(ValueError):
    """A connection or approval cannot be saved."""


@dataclass(frozen=True)
class Preset:
    id: str
    title: str
    transport: str
    target: str
    command: tuple[str, ...]
    secrets: tuple[str, ...]
    note: str
    blocked: bool = False
    provider: str = ""
    app_slug: str = ""


PRESETS: tuple[Preset, ...] = (
    Preset(
        "gmail",
        "Gmail",
        "remote",
        "https://gmailmcp.googleapis.com/mcp/v1",
        (),
        GOOGLE_SECRETS,
        "Sign in with the HERDZ Google account. Read and draft stay available. Send and delete wait for approval.",
        provider="google",
        app_slug="gmail",
    ),
    Preset(
        "calendar",
        "Google Calendar",
        "remote",
        "https://calendarmcp.googleapis.com/mcp/v1",
        (),
        GOOGLE_SECRETS,
        "Same Google OAuth client as Gmail. Send and delete wait for approval.",
        provider="google",
        app_slug="calendar",
    ),
    Preset(
        "drive",
        "Google Drive",
        "remote",
        "https://drivemcp.googleapis.com/mcp/v1",
        (),
        GOOGLE_SECRETS,
        "Same Google OAuth client as Gmail. Send and delete wait for approval.",
        provider="google",
        app_slug="drive",
    ),
    Preset(
        "telegram-user",
        "Telegram user account",
        "stdio",
        "telethon",
        (),
        TELEGRAM_SECRETS,
        "API id and hash from my.telegram.org. The one-time login stores the session under /srv/hermes/secrets and never prints it.",
        provider="telegram",
    ),
    Preset(
        "github",
        "GitHub",
        "remote",
        "https://api.githubcopilot.com/mcp/",
        (),
        GITHUB_SECRETS,
        "Connect with GitHub device login or the GITHUB_PAT secret. Captain uses this account for git and gh. Writes wait for approval.",
        provider="github",
    ),
    Preset(
        "notion",
        "Notion",
        "remote",
        "https://mcp.notion.com/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. No app to create first.",
        provider="dcr",
    ),
    Preset(
        "slack",
        "Slack",
        "remote",
        "https://mcp.slack.com/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. No public Events API URL.",
        provider="dcr",
    ),
    Preset(
        "linear",
        "Linear",
        "remote",
        "https://mcp.linear.app/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. No app to create first.",
        provider="dcr",
    ),
    Preset(
        "whatsapp",
        "WhatsApp",
        "blocked",
        "",
        (),
        (),
        "A personal linked-device session is excluded. WhatsApp treats it as an unofficial client.",
        blocked=True,
    ),
    Preset(
        "cloudflare",
        "Cloudflare",
        "remote",
        "https://mcp.cloudflare.com/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. DNS and firewall changes wait for approval.",
        provider="dcr",
    ),
    Preset(
        "vercel",
        "Vercel",
        "remote",
        "https://mcp.vercel.com",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. Deploys wait for approval.",
        provider="dcr",
    ),
    Preset(
        "figma",
        "Figma",
        "remote",
        "https://mcp.figma.com/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration.",
        provider="dcr",
    ),
    Preset(
        "supabase",
        "Supabase",
        "remote",
        "https://mcp.supabase.com/mcp",
        (),
        (),
        "Remote MCP with OAuth dynamic registration.",
        provider="dcr",
    ),
    Preset(
        "stripe",
        "Stripe",
        "remote",
        "https://mcp.stripe.com",
        (),
        (),
        "Remote MCP with OAuth dynamic registration. Charges wait for approval.",
        provider="dcr",
    ),
    Preset(
        "oci",
        "OCI read-only",
        "policy",
        "instance-principal",
        (),
        (),
        "No API key. Add an inspect-only policy on the existing dynamic group.",
    ),
    Preset(
        "playwright",
        "Playwright",
        "stdio",
        "@playwright/mcp@0.0.86",
        ("npx", "-y", "@playwright/mcp@0.0.86", "--headless", "--isolated"),
        (),
        "Pinned browser tools. Off until the host is allowed to spend the memory.",
    ),
    Preset(
        "filesystem",
        "Filesystem sandbox",
        "stdio",
        "@modelcontextprotocol/server-filesystem@2.4.2",
        ("npx", "-y", "@modelcontextprotocol/server-filesystem@2.4.2", "--read-only", SANDBOX_ROOT),
        (),
        "Read-only directory /srv/hermes/sandbox. Secrets and other homes stay outside it.",
    ),
    Preset(
        "web-fetch",
        "Web fetch",
        "stdio",
        "mcp-server-fetch==2026.12.5",
        ("uvx", "mcp-server-fetch==2026.12.5"),
        (),
        "Pinned fetch server. No API key.",
    ),
    Preset(
        "web-search",
        "Web search",
        "remote",
        "https://api.search.brave.com/res/v1/web/search",
        (),
        ("BRAVE_API_KEY",),
        "Brave Search free tier. Fetch still works when this secret is absent.",
    ),
)


def preset_by_id(preset_id: str) -> Preset:
    for preset in PRESETS:
        if preset.id == preset_id:
            return preset
    raise ConnectionError("unknown preset")


def needs_approval(action: str) -> bool:
    tokens = [part for part in re.split(r"[^a-z0-9]+", action.lower()) if part]
    return any(part in _DESTRUCTIVE for part in tokens)


def reject_secret_fields(payload: dict[str, Any]) -> None:
    """Refuse a body that tries to carry a credential value."""
    for key, value in payload.items():
        folded = key.lower().replace("-", "_")
        if folded in _SECRET_KEYS or folded.endswith("_token") or folded.endswith("_secret"):
            raise ConnectionError("send the secret name, not the secret value")
        if isinstance(value, str) and value.startswith("sk-"):
            raise ConnectionError("send the secret name, not the secret value")


def _https_url(value: str) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ConnectionError("remote connections use an https URL with no embedded secret")
    return value.strip()


def _pinned_command(command: list[str]) -> list[str]:
    if not command or command[0] not in {"npx", "uvx"}:
        raise ConnectionError("stdio connections start with npx or uvx and a pinned package")
    if any(any(char in part for char in ";|&`$<>") for part in command):
        raise ConnectionError("stdio command cannot use a shell")
    packages = [part for part in command if "@" in part or "==" in part]
    if not packages or not all(_PIN.search(part.split()[-1]) for part in packages):
        raise ConnectionError("pin the package version")
    for part in command:
        lowered = part.lower()
        if any(marker in lowered for marker in _FORBIDDEN_PATH):
            raise ConnectionError("that path is outside the sandbox")
    return command


@dataclass
class Connection:
    id: str
    title: str
    transport: str
    target: str
    command: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    enabled: bool = False
    agents: list[str] = field(default_factory=list)
    note: str = ""
    blocked: bool = False
    preset: str = ""
    provider: str = ""
    app_slug: str = ""

    def missing(self, present: Callable[[str], bool]) -> list[str]:
        return [name for name in self.secrets if not present(name)]

    def status(self, present: Callable[[str], bool], environment: str = DEVELOPMENT, session_ready: bool = False) -> str:
        if self.blocked:
            return "blocked"
        missing = self.missing(present)
        if missing:
            return "needs_secret"
        if self.provider == "telegram" and not session_ready:
            return "needs_login"
        if self.transport == "policy":
            return "needs_policy"
        if not self.enabled:
            return "disabled"
        return "saved"

    def public(self, present: Callable[[str], bool], environment: str = DEVELOPMENT, session_ready: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "transport": self.transport,
            "target": self.target,
            "command": self.command,
            "secrets": self.secrets,
            "missing": self.missing(present),
            "enabled": self.enabled,
            "agents": self.agents,
            "note": self.note,
            "preset": self.preset,
            "provider": self.provider,
            "app_slug": self.app_slug,
            "status": self.status(present, environment, session_ready),
        }


@dataclass
class Approval:
    id: str
    connection_id: str
    agent_id: str
    action: str
    state: str
    created_at: str
    decided_at: str = ""

    def public(self) -> dict[str, str]:
        return {
            "id": self.id,
            "connection_id": self.connection_id,
            "agent_id": self.agent_id,
            "action": self.action,
            "state": self.state,
            "title": f"{self.action} via {self.connection_id}",
            "created_at": self.created_at,
        }


def _now(moment: datetime | None) -> datetime:
    current = moment or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


class Catalog:
    """Host catalog. Enabling a row stores the choice. It does not start a process."""

    def __init__(
        self,
        path: Path,
        approvals_path: Path | None = None,
        *,
        present: Callable[[str], bool] | None = None,
        allow_browser: bool = False,
        environment: Callable[[], str] | None = None,
        session_ready: Callable[[str], bool] | None = None,
        account_ready: Callable[[str], bool] | None = None,
    ) -> None:
        self.path = path
        self.approvals_path = approvals_path or path.with_name("approvals.json")
        self.present = present or _env_present
        self.allow_browser = allow_browser
        self.environment = environment or _environment
        self.session_ready = session_ready or (lambda _ident: False)
        self.account_ready = account_ready or (lambda _ident: False)
        self.connections: dict[str, Connection] = {}
        self.approvals: dict[str, Approval] = {}
        self._load()

    def _load(self) -> None:
        from hermes_swarm.secret_files import tighten_secret_file

        if self.path.is_file():
            tighten_secret_file(self.path)
        if self.approvals_path.is_file():
            tighten_secret_file(self.approvals_path)
        if self.path.is_file():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for item in raw.get("connections", []):
                conn = Connection(**{key: item[key] for key in Connection.__dataclass_fields__ if key in item})
                self.connections[conn.id] = conn
        if self.approvals_path.is_file():
            raw = json.loads(self.approvals_path.read_text(encoding="utf-8"))
            for item in raw.get("approvals", []):
                approval = Approval(**{key: item[key] for key in Approval.__dataclass_fields__ if key in item})
                self.approvals[approval.id] = approval

    def save(self) -> None:
        from hermes_swarm.secret_files import write_secret_text

        payload = {
            "connections": [
                {
                    "id": item.id,
                    "title": item.title,
                    "transport": item.transport,
                    "target": item.target,
                    "command": item.command,
                    "secrets": item.secrets,
                    "enabled": item.enabled,
                    "agents": item.agents,
                    "note": item.note,
                    "blocked": item.blocked,
                    "preset": item.preset,
                    "provider": item.provider,
                    "app_slug": item.app_slug,
                }
                for item in self.connections.values()
            ]
        }
        write_secret_text(self.path, json.dumps(payload, indent=2) + "\n")
        decisions = {"approvals": [item.public() | {"decided_at": item.decided_at, "created_at": item.created_at} for item in self.approvals.values()]}
        write_secret_text(self.approvals_path, json.dumps(decisions, indent=2) + "\n")

    def public(self) -> dict[str, Any]:
        self.expire()
        return {
            "presets": [
                {
                    "id": item.id,
                    "title": item.title,
                    "transport": item.transport,
                    "secrets": list(item.secrets),
                    "note": item.note,
                    "blocked": item.blocked,
                    "provider": item.provider,
                    "app_slug": item.app_slug,
                }
                for item in PRESETS
            ],
            "connections": [
                item.public(self._present_for(item), self.environment(), self.session_ready(item.id))
                for item in self.connections.values()
            ],
            "approvals": [item.public() for item in self.approvals.values() if item.state == "pending"],
        }

    def add_preset(self, preset_id: str) -> Connection:
        preset = preset_by_id(preset_id)
        if preset.id in self.connections:
            return self.connections[preset.id]
        conn = Connection(
            id=preset.id,
            title=preset.title,
            transport=preset.transport,
            target=preset.target,
            command=list(preset.command),
            secrets=list(preset.secrets),
            note=preset.note,
            blocked=preset.blocked,
            preset=preset.id,
            provider=preset.provider,
            app_slug=preset.app_slug,
        )
        self.connections[conn.id] = conn
        self.save()
        return conn

    def add_custom(self, payload: dict[str, Any]) -> Connection:
        reject_secret_fields(payload)
        kind = str(payload.get("kind") or "")
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ConnectionError("title is required")
        ident = str(payload.get("id") or "").strip() or _slug(title)
        if ident in self.connections or not _SLUG.match(ident):
            raise ConnectionError("choose a short unused id")
        if kind == "remote":
            target = _https_url(str(payload.get("url") or ""))
            command = []
            secrets = _secret_names(payload.get("secrets") or [])
            transport = "remote"
            provider = str(payload.get("provider") or "dcr")
            app_slug = str(payload.get("app_slug") or "")
            if provider != "dcr":
                raise ConnectionError("remote provider must be dcr")
        elif kind == "stdio":
            command = _pinned_command([str(part) for part in payload.get("command") or []])
            target = command[2] if len(command) > 2 else command[-1]
            secrets = _secret_names(payload.get("secrets") or [])
            transport = "stdio"
            provider = ""
            app_slug = ""
        elif kind == "rest":
            target = _https_url(str(payload.get("url") or ""))
            command = []
            secrets = _secret_names(payload.get("secrets") or [])
            if not secrets:
                raise ConnectionError("name the environment variable that holds the token")
            transport = "rest"
            provider = ""
            app_slug = ""
        else:
            raise ConnectionError("kind must be remote, stdio, or rest")
        conn = Connection(
            id=ident,
            title=title,
            transport=transport,
            target=target,
            command=command,
            secrets=secrets,
            note=str(payload.get("note") or "")[:240],
            provider=provider,
            app_slug=app_slug,
        )
        self.connections[conn.id] = conn
        self.save()
        return conn

    def set_enabled(self, ident: str, enabled: bool) -> Connection:
        conn = self._get(ident)
        if conn.blocked:
            raise ConnectionError(conn.note or "this preset stays off")
        if enabled and conn.missing(self._present_for(conn)):
            missing = ", ".join(conn.missing(self._present_for(conn)))
            raise ConnectionError(f"missing {missing}")
        if enabled and conn.transport == "policy":
            raise ConnectionError("OCI stays read-only through the instance policy, not an enabled token")
        if enabled and conn.preset == "playwright" and not self.allow_browser:
            raise ConnectionError("Playwright stays off on this host until browser tools are allowed")
        conn.enabled = enabled
        self.save()
        return conn

    def set_agents(self, ident: str, agents: list[str]) -> Connection:
        from hermes_swarm.hermes_skills import is_captain

        conn = self._get(ident)
        cleaned = []
        for agent in agents:
            name = str(agent).strip()
            if is_captain(name):
                raise ConnectionError("captain profiles do not receive connections")
            if not _SLUG.match(name):
                raise ConnectionError("agent id is invalid")
            if name not in cleaned:
                cleaned.append(name)
        conn.agents = cleaned
        self.save()
        return conn

    def request_approval(self, connection_id: str, agent_id: str, action: str, moment: datetime | None = None) -> Approval:
        conn = self._get(connection_id)
        if agent_id not in conn.agents:
            raise ConnectionError("this agent is not allowed to use that connection")
        text = " ".join(action.split())
        if not text or len(text) > 80 or not needs_approval(text):
            raise ConnectionError("name one send, delete, or publish action")
        current = _now(moment)
        self.expire(current)
        approval = Approval(
            id=f"apr-{len(self.approvals) + 1}",
            connection_id=connection_id,
            agent_id=agent_id,
            action=text,
            state="pending",
            created_at=_stamp(current),
        )
        self.approvals[approval.id] = approval
        self.save()
        return approval

    def decide(self, approval_id: str, decision: str, moment: datetime | None = None) -> Approval:
        self.expire(moment)
        approval = self.approvals.get(approval_id)
        if approval is None or approval.state != "pending":
            raise ConnectionError("that approval is not pending")
        if decision not in {"approve", "deny"}:
            raise ConnectionError("decision must be approve or deny")
        approval.state = "approved" if decision == "approve" else "denied"
        approval.decided_at = _stamp(_now(moment))
        self.save()
        return approval

    def expire(self, moment: datetime | None = None) -> None:
        current = _now(moment)
        changed = False
        for approval in self.approvals.values():
            if approval.state != "pending":
                continue
            created = datetime.fromisoformat(approval.created_at)
            if current - created >= APPROVAL_TIMEOUT:
                approval.state = "denied"
                approval.decided_at = _stamp(current)
                changed = True
        if changed and self.path.parent.exists():
            self.save()

    def authorize(self, agent_id: str, connection_id: str, action: str, moment: datetime | None = None) -> str:
        conn = self._get(connection_id)
        ready = self.session_ready(connection_id) if conn.provider == "telegram" else False
        if conn.status(self._present_for(conn), self.environment(), ready) != "saved":
            raise ConnectionError("connection is not saved for use")
        if agent_id not in conn.agents:
            raise ConnectionError("this agent is not allowed to use that connection")
        if needs_approval(action):
            self.expire(moment)
            fresh = [
                item
                for item in self.approvals.values()
                if item.state == "approved"
                and item.connection_id == connection_id
                and item.agent_id == agent_id
                and item.action == " ".join(action.split())
            ]
            if not fresh:
                raise ConnectionError("approval required")
        return "allowed"

    def _present_for(self, conn: Connection):
        """Gmail's web sign-in replaces the Desktop client secrets once an account is stored."""

        def present(name: str) -> bool:
            if conn.id == "gmail" and name.startswith("GOOGLE_") and self.account_ready(conn.id):
                return True
            return self.present(name)

        return present

    def _get(self, ident: str) -> Connection:
        conn = self.connections.get(ident)
        if conn is None:
            raise ConnectionError("unknown connection")
        return conn


def _slug(title: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")
    if not _SLUG.match(text):
        raise ConnectionError("title must become a short id")
    return text


def _secret_names(values: Any) -> list[str]:
    if not isinstance(values, list):
        raise ConnectionError("secrets must be a list of environment names")
    names = []
    for value in values:
        name = str(value).strip()
        if not _ENV_NAME.match(name):
            raise ConnectionError("secret names are environment variables, not values")
        names.append(name)
    return names


def _env_present(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _environment() -> str:
    return DEVELOPMENT
