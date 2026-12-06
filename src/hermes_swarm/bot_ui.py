"""Hermes Swarm Bot: a loopback UI in front of the Hermes API.

The browser never receives the gateway API key. Agent files and the
password stay on the host.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from hermes_swarm.bot_agents import (
    FLASH_MODEL,
    MODELS,
    PRO_MODEL,
    Agent,
    AgentError,
    dump_store,
    _give_to_bot_owner,
    load_store,
    model_reply,
    parse_model_command,
    parse_novoagente,
    polygon_svg,
    profile_files,
    session_model,
    set_session_model,
    slugify,
    topic_routes,
    validate_agent,
)
from hermes_swarm.connections import Catalog, ConnectionError
from hermes_swarm.paths import repo_root

WEB_ROOT = repo_root() / "web" / "swarm-bot"
USERNAME = "diogo"


class BotUIError(ValueError):
    """The UI request cannot be completed."""


def sign_session(secret: bytes, username: str, now: int | None = None) -> str:
    issued = int(time.time() if now is None else now)
    payload = f"{username}.{issued}".encode()
    digest = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return f"{username}.{issued}.{digest}"


def read_session(secret: bytes, token: str, now: int | None = None) -> str:
    parts = token.split(".")
    if len(parts) != 3:
        raise BotUIError("sign in required")
    username, issued_text, digest = parts
    try:
        issued = int(issued_text)
    except ValueError as exc:
        raise BotUIError("sign in required") from exc
    current = int(time.time() if now is None else now)
    if current - issued > 60 * 60 * 12 or issued > current + 30:
        raise BotUIError("sign in required")
    expected = hmac.new(secret, f"{username}.{issued}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, digest):
        raise BotUIError("sign in required")
    return username


def check_login(username: str, password: str, expected_password: str) -> bool:
    given_user = username.strip().encode()
    given_pass = password.encode()
    user_ok = hmac.compare_digest(given_user, USERNAME.encode()) if len(given_user) == len(USERNAME) else False
    pass_ok = hmac.compare_digest(given_pass, expected_password.encode()) if len(given_pass) == len(expected_password.encode()) else False
    return user_ok and pass_ok


def chat_request(api_base: str, api_key: str, profile: str, session_id: str, message: str, model: str) -> urllib.request.Request:
    if model not in MODELS:
        raise BotUIError("unknown model")
    body = {"message": message, "model": model, "provider": "deepseek"}
    url = f"{api_base.rstrip('/')}/p/{profile}/api/sessions/{session_id}/chat/stream"
    return urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )


def _sse_text(raw: str) -> str:
    parts: list[str] = []
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[5:].strip() or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            delta = payload.get("delta") or payload.get("text") or ""
            if isinstance(delta, str):
                parts.append(delta)
    return "".join(parts)


def public_error(text: str, secret: str) -> str:
    if secret and secret in text:
        return "gateway request failed"
    return text[:240]


class AgentDirectory:
    """Create, edit, and archive agents. Telegram and Hermes calls are injected."""

    def __init__(
        self,
        store_path: Path,
        session_path: Path,
        *,
        chat_id: str = "",
        user_ids: tuple[str, ...] = (),
        install_profile: Callable[[Agent, dict[str, str]], None] | None = None,
        ensure_topic: Callable[[Agent], str] | None = None,
        close_topic: Callable[[Agent], None] | None = None,
        rewrite_routes: Callable[[list[dict[str, str]]], None] | None = None,
    ) -> None:
        self.store_path = store_path
        self.session_path = session_path
        self.chat_id = chat_id
        self.user_ids = user_ids
        self.install_profile = install_profile or (lambda _agent, _files: None)
        self.ensure_topic = ensure_topic or (lambda _agent: "")
        self.close_topic = close_topic or (lambda _agent: None)
        self.rewrite_routes = rewrite_routes or (lambda _routes: None)
        self.agents = load_store(store_path)
        self.sessions = self._load_sessions()

    def _load_sessions(self) -> dict[str, str]:
        if not self.session_path.is_file():
            return {}
        raw = json.loads(self.session_path.read_text(encoding="utf-8"))
        return {str(key): str(value) for key, value in (raw.get("sessions") or {}).items()}

    def save(self) -> None:
        dump_store(self.store_path, self.agents)
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_path.write_text(
            json.dumps({"sessions": self.sessions}, indent=2) + "\n",
            encoding="utf-8",
        )
        self.session_path.chmod(0o600)
        _give_to_bot_owner(self.session_path)
        if self.chat_id:
            self.rewrite_routes(topic_routes(self.chat_id, self.agents, self.user_ids))

    def list_public(self) -> list[dict]:
        return [agent.public() for agent in self.agents.values()]

    def create(self, fields: dict) -> Agent:
        name = str(fields.get("name") or "").strip()
        agent = Agent(
            id=slugify(name),
            name=name,
            description=str(fields.get("description") or "").strip(),
            instructions=str(fields.get("instructions") or fields.get("description") or "").strip(),
            model=FLASH_MODEL,
            tools=list(fields.get("tools") or ["web", "memory", "todo", "clarify"]),
            avatar_seed=str(fields.get("avatar_seed") or ""),
        )
        validate_agent(agent, self.agents)
        self.install_profile(agent, profile_files(agent))
        agent.topic_id = self.ensure_topic(agent) or agent.topic_id
        self.agents[agent.id] = agent
        self.save()
        return agent

    def update(self, agent_id: str, fields: dict) -> Agent:
        current = self.agents.get(agent_id)
        if current is None:
            raise AgentError("agent not found")
        current.name = str(fields.get("name") or current.name).strip()
        current.description = str(fields.get("description") or current.description).strip()
        current.instructions = str(fields.get("instructions") or current.instructions).strip()
        if "tools" in fields:
            current.tools = list(fields["tools"])
        if fields.get("avatar_seed"):
            current.avatar_seed = str(fields["avatar_seed"])
        current.model = FLASH_MODEL
        validate_agent(current, {key: value for key, value in self.agents.items() if key != agent_id})
        self.install_profile(current, profile_files(current))
        if not current.topic_id:
            current.topic_id = self.ensure_topic(current) or ""
        self.agents[agent_id] = current
        self.save()
        return current

    def archive(self, agent_id: str) -> Agent:
        current = self.agents.get(agent_id)
        if current is None:
            raise AgentError("agent not found")
        if agent_id == "general":
            raise AgentError("the General topic stays open")
        current.archived = True
        self.close_topic(current)
        self.agents[agent_id] = current
        self.save()
        return current

    def command(self, text: str, session_key: str, user_allowed: bool) -> str | None:
        switch = parse_model_command(text)
        if switch:
            set_session_model(self.sessions, session_key, switch)
            self.save()
            return model_reply(switch)
        if not text.strip().lower().startswith("/novoagente"):
            return None
        if not user_allowed:
            raise AgentError("only the allowed user can create agents")
        name, description = parse_novoagente(text)
        self.create({"name": name, "description": description, "instructions": description})
        return f"Agent {name} is ready. Default model is {FLASH_MODEL}."

    def active_model(self, session_key: str) -> str:
        return session_model(self.sessions, session_key)


def _cookie(header: str) -> str:
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "hsb":
            return value
    return ""


class BotHandler(BaseHTTPRequestHandler):
    directory: AgentDirectory
    password: str
    secret: bytes
    api_base: str
    api_key: str
    web_root: Path
    catalog: Catalog | None = None

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json", extra)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length > 100_000:
            raise BotUIError("request is too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode() or "{}")
        if not isinstance(data, dict):
            raise BotUIError("expected an object")
        return data

    def _user(self) -> str:
        return read_session(self.secret, _cookie(self.headers.get("Cookie") or ""))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/agents":
            self._guard(lambda: self._json(200, {"agents": self.directory.list_public(), "models": list(MODELS), "default_model": FLASH_MODEL}))
            return
        if path == "/api/model":
            query = parse_qs(urlparse(self.path).query)
            key = (query.get("session") or ["panel"])[0]
            self._guard(lambda: self._json(200, {"model": self.directory.active_model(key), "default_model": FLASH_MODEL}))
            return
        if path == "/api/tasks":
            self._guard(lambda: self._json(200, {"tasks": [], "approvals": self._pending_approvals()}))
            return
        if path == "/api/connections":
            self._guard(lambda: self._json(200, self._catalog().public()))
            return
        if path == "/manifest.webmanifest":
            self._file("manifest.webmanifest", "application/manifest+json")
            return
        if path in {"/", "/index.html"}:
            self._file("index.html", "text/html; charset=utf-8")
            return
        name = path.lstrip("/")
        if name in {"app.css", "app.js", "sw.js", "icon-192.png", "icon-512.png"}:
            kind = "text/css" if name.endswith(".css") else "application/javascript" if name.endswith(".js") else "image/png"
            self._file(name, kind)
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/login":
                self._login()
                return
            if path == "/api/logout":
                self._json(200, {"ok": True}, {"Set-Cookie": "hsb=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"})
                return
            self._user()
            if path == "/api/agents":
                agent = self.directory.create(self._read_json())
                self._json(201, {"agent": agent.public()})
                return
            if path == "/api/model":
                body = self._read_json()
                model = str(body.get("model") or "")
                key = str(body.get("session") or "panel")
                if model not in MODELS:
                    raise BotUIError("unknown model")
                set_session_model(self.directory.sessions, key, model)
                self.directory.save()
                self._json(200, {"model": model, "note": model_reply(model)})
                return
            if path == "/api/chat":
                self._chat()
                return
            if path == "/api/command":
                body = self._read_json()
                reply = self.directory.command(str(body.get("text") or ""), str(body.get("session") or "telegram"), True)
                self._json(200, {"reply": reply or ""})
                return
            if path == "/api/connections":
                self._add_connection()
                return
            if self._connection_action(path):
                return
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "archive":
                agent = self.directory.archive(parts[2])
                self._json(200, {"agent": agent.public()})
                return
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "avatar":
                agent = self.directory.update(parts[2], {"avatar_seed": f"{parts[2]}-{int(time.time())}"})
                self._json(200, {"agent": agent.public(), "avatar": polygon_svg(agent.avatar_seed)})
                return
            self._json(404, {"error": "not found"})
        except (AgentError, BotUIError, ConnectionError, json.JSONDecodeError) as exc:
            self._json(400, {"error": public_error(str(exc), self.api_key)})

    def do_PATCH(self) -> None:
        try:
            self._user()
            parts = urlparse(self.path).path.strip("/").split("/")
            if len(parts) != 3 or parts[:2] != ["api", "agents"]:
                self._json(404, {"error": "not found"})
                return
            agent = self.directory.update(parts[2], self._read_json())
            self._json(200, {"agent": agent.public()})
        except (AgentError, BotUIError, json.JSONDecodeError) as exc:
            self._json(400, {"error": public_error(str(exc), self.api_key)})

    def _chat(self) -> None:
        body = self._read_json()
        profile = str(body.get("agent") or "")
        message = str(body.get("message") or "").strip()
        session_key = str(body.get("session") or profile or "panel")
        if profile not in self.directory.agents or not message:
            raise BotUIError("agent and message are required")
        model = self.directory.active_model(session_key)
        if os.environ.get("HERMES_SWARM_BOT_DEMO") == "1":
            self._json(200, {"model": model, "reply": f"pong\n\n```python\nprint({profile!r})\n```"})
            return
        if not self.api_key:
            self._json(503, {"error": "gateway api is not configured", "model": model})
            return
        request = chat_request(self.api_base, self.api_key, profile, str(body.get("hermes_session") or "swarm-bot"), message, model)
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                raw = response.read().decode("utf-8", "replace")
        except Exception:
            self._json(502, {"error": "gateway request failed", "model": model})
            return
        if self.api_key in raw:
            raw = raw.replace(self.api_key, "")
        reply = _sse_text(raw) or raw[-2000:]
        self._json(200, {"model": model, "reply": reply})

    def _catalog(self) -> Catalog:
        if self.catalog is None:
            raise BotUIError("connections are not configured")
        return self.catalog

    def _pending_approvals(self) -> list[dict]:
        if self.catalog is None:
            return []
        return self.catalog.public()["approvals"]

    def _add_connection(self) -> None:
        body = self._read_json()
        if body.get("preset"):
            conn = self._catalog().add_preset(str(body["preset"]))
        else:
            conn = self._catalog().add_custom(body)
        self._json(201, {"connection": conn.public(self._catalog().present)})

    def _connection_action(self, path: str) -> bool:
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["api", "connections"]:
            ident, action = parts[2], parts[3]
            body = self._read_json()
            catalog = self._catalog()
            if action == "enable":
                conn = catalog.set_enabled(ident, True)
            elif action == "disable":
                conn = catalog.set_enabled(ident, False)
            elif action == "agents":
                conn = catalog.set_agents(ident, list(body.get("agents") or []))
            else:
                return False
            self._json(200, {"connection": conn.public(catalog.present)})
            return True
        if len(parts) == 3 and parts[:2] == ["api", "approvals"] and parts[2] == "request":
            body = self._read_json()
            approval = self._catalog().request_approval(
                str(body.get("connection") or ""),
                str(body.get("agent") or ""),
                str(body.get("action") or ""),
            )
            self._json(201, {"approval": approval.public()})
            return True
        if len(parts) == 4 and parts[:2] == ["api", "approvals"]:
            approval = self._catalog().decide(parts[2], str(self._read_json().get("decision") or ""))
            self._json(200, {"approval": approval.public()})
            return True
        return False

    def _login(self) -> None:
        body = self._read_json()
        if not check_login(str(body.get("username") or ""), str(body.get("password") or ""), self.password):
            self._json(401, {"error": "sign in failed"})
            return
        token = sign_session(self.secret, USERNAME)
        self._json(200, {"ok": True, "username": USERNAME}, {"Set-Cookie": f"hsb={token}; HttpOnly; SameSite=Lax; Path=/"})

    def _guard(self, action: Callable[[], None]) -> None:
        try:
            self._user()
            action()
        except BotUIError as exc:
            self._json(401, {"error": str(exc)})

    def _file(self, name: str, content_type: str) -> None:
        path = (self.web_root / name).resolve()
        if self.web_root.resolve() not in path.parents and path != self.web_root.resolve():
            self._send(404, b"not found", "text/plain")
            return
        if not path.is_file():
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, path.read_bytes(), content_type)


def make_server(
    host: str,
    port: int,
    directory: AgentDirectory,
    password: str,
    secret: bytes,
    api_base: str,
    api_key: str,
    catalog: Catalog | None = None,
) -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise BotUIError("the bot UI binds loopback only")

    class Bound(BotHandler):
        pass

    Bound.directory = directory
    Bound.password = password
    Bound.secret = secret
    Bound.api_base = api_base
    Bound.api_key = api_key
    Bound.web_root = WEB_ROOT
    Bound.catalog = catalog
    return ThreadingHTTPServer((host, port), Bound)


def main() -> None:
    host = os.environ.get("HERMES_SWARM_BOT_HOST", "127.0.0.1")
    port = int(os.environ.get("HERMES_SWARM_BOT_PORT", "9120"))
    store = Path(os.environ.get("HERMES_SWARM_BOT_STORE", "/srv/hermes/swarm-bot/agents.json"))
    sessions = Path(os.environ.get("HERMES_SWARM_BOT_SESSIONS", "/srv/hermes/swarm-bot/session-models.json"))
    password = Path(os.environ.get("HERMES_SWARM_BOT_PASSWORD_FILE", "/srv/hermes/secrets/dashboard-password")).read_text(encoding="utf-8").strip()
    secret_path = Path(os.environ.get("HERMES_SWARM_BOT_SECRET_FILE", "/srv/hermes/secrets/bot-ui-session"))
    if not secret_path.is_file():
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text(os.urandom(32).hex(), encoding="utf-8")
        secret_path.chmod(0o600)
    directory = AgentDirectory(store, sessions)
    catalog = Catalog(Path(os.environ.get("HERMES_SWARM_CONNECTIONS", "/srv/hermes/swarm-bot/connections.json")))
    if os.environ.get("HERMES_SWARM_BOT_LIVE") == "1":
        from hermes_swarm.bot_host import live_directory

        directory = live_directory(store, sessions)
    key_file = Path(os.environ.get("HERMES_SWARM_API_KEY_FILE", "/srv/hermes/secrets/api-server-key"))
    api_key = key_file.read_text(encoding="utf-8").strip() if key_file.is_file() else os.environ.get("API_SERVER_KEY", "")
    server = make_server(
        host,
        port,
        directory,
        password,
        secret_path.read_text(encoding="utf-8").strip().encode(),
        os.environ.get("HERMES_SWARM_API_BASE", "http://127.0.0.1:8642"),
        api_key,
        catalog,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
