"""Hermes Swarm Bot: a loopback UI in front of the Hermes API.

The browser never receives the gateway API key. Agent files and the
password stay on the host.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote, urlparse

from hermes_swarm.bot_agents import (
    FLASH_MODEL,
    MODELS,
    PRO_MODEL,
    Agent,
    AgentError,
    cadu_mark,
    discover_agents,
    dump_store,
    _give_to_bot_owner,
    load_store,
    model_reply,
    parse_model_command,
    parse_novoagente,
    orchestrator_roster,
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
from hermes_swarm.public_origin import SESSION_MAX_AGE
from hermes_swarm.model_catalog import CatalogError
from hermes_swarm.attachments import AttachmentError
from hermes_swarm.ui_reverse import (
    VISION_MODEL,
    UiReverseError,
    asks_study_record,
    ledger_reply,
    load_last_ledger,
    load_study_config,
    save_last_ledger,
    save_study_config,
    study_config,
)

WEB_ROOT = repo_root() / "web" / "swarm-bot"
_SHELL_CACHE = "no-cache, no-store, must-revalidate"
USERNAME = "diogo"


_ZIP_MARKER_RE = re.compile(r"\[\[herdz-zip:([^\]]*)\]\]")


def _zip_marker_for_ui(text: str) -> str:
    """Rewrite [[herdz-zip:batch=ID&agent=X]] to [[herdz-batch:ID]], which the chat UI renders as a download link."""
    def repl(m: "re.Match[str]") -> str:
        b = re.search(r"batch=([a-f0-9]{8,32})", m.group(1))
        return f"[[herdz-batch:{b.group(1)}]]" if b else ""
    return _ZIP_MARKER_RE.sub(repl, text)


class BotUIError(ValueError):
    """The UI request cannot be completed."""


def _activity_file(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "agent-activity.json"


def load_agent_activity(home: Path | None) -> dict[str, str]:
    if home is None:
        return {}
    path = _activity_file(home)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    talked = raw.get("talked") if isinstance(raw.get("talked"), dict) else raw
    return {str(key): str(value) for key, value in talked.items() if isinstance(value, str) and value}


def mark_agent_talked(home: Path | None, agent_id: str, *, stamp: str = "") -> str:
    """Record that a panel message was sent to this agent. Captain stays out."""
    agent = (agent_id or "").strip()
    if home is None or not agent or agent == "captain-first-mate":
        return ""
    when = stamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path = _activity_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    talked = load_agent_activity(home)
    talked[agent] = when
    path.write_text(json.dumps({"talked": talked}, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o640)
    try:
        from hermes_swarm.bot_host import apply_data_owner

        apply_data_owner(path, Path(home), 0o640)
    except Exception:
        try:
            os.chown(path, 10000, 10000)
        except OSError:
            pass
    return when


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
    if current - issued >= SESSION_MAX_AGE or issued > current + 30:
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


_PROFILE = re.compile(r"^[a-z][a-z0-9-]{0,40}$")


def profile_api_root(api_base: str, profile: str) -> str:
    base = api_base.rstrip("/")
    if profile in {"", "default"}:
        return base
    if not _PROFILE.fullmatch(profile):
        raise BotUIError("unknown profile")
    return f"{base}/p/{profile}"


def completion_request(
    api_base: str,
    api_key: str,
    profile: str,
    model: str,
    messages: list[dict],
    provider: str = "",
    stream: bool = False,
) -> urllib.request.Request:
    """Chat completion. Hermes ignores a bare model name, so the provider goes with it."""
    from hermes_swarm.model_catalog import valid_model_id

    if not valid_model_id(model):
        raise BotUIError("unknown model")
    url = f"{profile_api_root(api_base, profile)}/v1/chat/completions"
    body: dict = {"model": model, "messages": messages}
    if provider:
        body["provider"] = provider
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if stream:
        body["stream"] = True
        headers["Accept"] = "text/event-stream"
    return urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )


def response_runtime(payload: dict) -> dict[str, str]:
    """Provider and model the API says it used. The assistant text is not a source."""
    runtime = payload.get("runtime") if isinstance(payload, dict) else None
    if isinstance(runtime, dict) and (runtime.get("model") or runtime.get("provider")):
        return {
            "provider": str(runtime.get("provider") or ""),
            "model": str(runtime.get("model") or ""),
            "source": "runtime",
        }
    if isinstance(payload, dict) and payload.get("model"):
        return {"provider": "", "model": str(payload.get("model") or ""), "source": "response"}
    if isinstance(payload, dict) and payload.get("modelVersion"):
        return {"provider": "", "model": str(payload.get("modelVersion") or ""), "source": "response"}
    return {"provider": "", "model": "", "source": ""}


def model_stamp(runtime: dict[str, str], requested_provider: str, requested_model: str, *, cost: str = "") -> str:
    served_model = runtime.get("model") or ""
    served_provider = runtime.get("provider") or ""
    if not served_model:
        return "Model for this turn: the API did not return model metadata."
    served = f"{served_provider} {served_model}".strip()
    asked = f"{requested_provider} {requested_model}".strip()
    cost_raw = (cost or "").strip()
    if cost_raw and not cost_raw.startswith("$"):
        cost_raw = f"${cost_raw}"
    cost_bit = f" Est. cost: {cost_raw}." if cost_raw else ""
    if served_model != requested_model and served_provider and served_provider != requested_provider:
        return f"Model for this turn: {served}. Selected in the panel: {asked}.{cost_bit}"
    return f"Model for this turn: {served}.{cost_bit}"


def _profile_snapshot(home: Path) -> bytes:
    chunks: list[bytes] = []
    general = home / "config.yaml"
    if general.is_file():
        chunks.append(general.read_bytes())
    folder = home / "profiles"
    if folder.is_dir():
        for path in sorted(folder.glob("*/config.yaml")):
            chunks.append(path.read_bytes())
        for path in sorted(folder.glob("*/mcp.json")):
            chunks.append(path.read_bytes())
        for path in sorted(folder.glob("*/herdz-grants.json")):
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


def history_message(role: str, text: str) -> str:
    """Drop DSML tool markup before a prior turn is sent again."""
    from hermes_swarm.dsml import display_assistant_text, split_dsml

    visible, calls = split_dsml(text or "")
    if visible.strip():
        return visible
    if calls or "DSML" in (text or ""):
        if role == "assistant":
            return display_assistant_text(text)
        return "Tool call"
    return (text or "").strip()


def completion_text(raw: str) -> str:
    """Read the assistant text. DeepSeek sometimes puts it beside an empty content field."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content") or ""
                if isinstance(text, str):
                    parts.append(text)
        content = "".join(parts)
    from hermes_swarm.dsml import display_assistant_text

    if isinstance(content, str) and content.strip():
        return display_assistant_text(content.strip())
    for key in ("reasoning_content", "reasoning"):
        extra = message.get(key)
        if isinstance(extra, str) and extra.strip():
            return display_assistant_text(extra.strip())
    return ""


def chat_request(api_base: str, api_key: str, profile: str, session_id: str, message: str, model: str) -> urllib.request.Request:
    if model not in MODELS:
        raise BotUIError("unknown model")
    body = {"message": message, "model": model, "provider": "deepseek"}
    url = f"{profile_api_root(api_base, profile)}/api/sessions/{session_id}/chat/stream"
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


def create_session_request(api_base: str, api_key: str, profile: str, session_id: str) -> urllib.request.Request:
    url = f"{profile_api_root(api_base, profile)}/api/sessions"
    return urllib.request.Request(
        url,
        data=json.dumps({"id": session_id}).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )


def history_request(api_base: str, api_key: str, profile: str, session_id: str) -> urllib.request.Request:
    url = f"{profile_api_root(api_base, profile)}/api/sessions/{session_id}/messages"
    return urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})


def telegram_session_id(db: Path, thread_id: str) -> str:
    from hermes_swarm.hermes_transcript import find_thread_session

    return find_thread_session(db, thread_id)


def resolve_chat_target(home: Path | None, agent: Agent) -> tuple[str, str]:
    """Use the Hermes session Telegram already writes for this topic."""
    from hermes_swarm.hermes_transcript import resolve_chat_target as shared_target

    return shared_target(home, agent)


def message_lines(payload: dict) -> list[dict[str, str]]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    lines = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            lines.append({"role": role, "text": content})
    return lines


def _sse_text(raw: str) -> str:
    deltas: list[str] = []
    completed = ""
    event = ""
    for line in raw.splitlines():
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
            continue
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[5:].strip() or "{}")
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if event in {"", "assistant.delta"}:
            delta = payload.get("delta") or ""
            if isinstance(delta, str):
                deltas.append(delta)
        elif event == "assistant.completed":
            content = payload.get("content")
            if isinstance(content, str):
                completed = content
    text = "".join(deltas).strip()
    return text or completed.strip()


def secret_from_env_file(name: str, path: Path) -> str:
    """Read one assignment from an env file. The value is never logged."""
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return value.strip().strip("'\"")
    return ""



def _conversation_title_for_ui(home, agent, profile: str, session_id: str, canonical: bool) -> str:
    """Stored/auto title for the conversation the transcript belongs to ('' when unknown)."""
    if home is None or agent is None:
        return ""
    try:
        from hermes_swarm.hermes_transcript import MAIN_TITLE_KEY, main_conversation_title, panel_conversations

        if canonical:
            return main_conversation_title(Path(home), agent)
        row = panel_conversations(Path(home), agent.id).get(session_id)
        if isinstance(row, dict) and session_id != MAIN_TITLE_KEY:
            return str(row.get("title") or "")
    except Exception:
        return ""
    return ""


def read_named_secret(name: str, home: Path | None) -> str:
    """Read one secret from the environment, then the Hermes home. Never log it."""
    try:
        from hermes_swarm.secrets_vault import lookup_secret

        vaulted = lookup_secret(name, home)
        if vaulted:
            return vaulted
    except Exception:
        pass
    current = os.environ.get(name, "").strip()
    if current:
        return current
    if home is None:
        return ""
    named = home / "secrets" / name.lower().replace("_", "-")
    if named.is_file():
        try:
            return named.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return secret_from_env_file(name, home / ".env")


def _topic_names(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    nested = loaded.get("topics")
    source = nested if isinstance(nested, dict) else loaded
    return {str(key): str(value) for key, value in source.items() if str(value).isdigit()}


def public_error(text: str, secret: str = "") -> str:
    from hermes_swarm.run_log import redact

    secrets = [secret] if secret else []
    return redact(text, secrets)[:500]


def _http_error_detail(exc: urllib.error.HTTPError, api_key: str) -> str:
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        raw = ""
    if api_key and api_key in raw:
        raw = raw.replace(api_key, "")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw[:200].strip()
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("detail") or "")[:200]
        if isinstance(error, str):
            return error[:200]
        message = payload.get("message")
        if isinstance(message, str):
            return message[:200]
    return raw[:200].strip()


def format_gateway_failure(failure: str, detail: str = "") -> str:
    text = (failure or "error").strip()
    if text.startswith("http "):
        code = text.split(" ", 1)[1].strip()
        body = (detail or "").strip()
        if body:
            return f"Model returned {code}: {body}"
        return f"Model returned {code}"
    if text.isdigit():
        return f"Model returned {text}: {detail}" if detail else f"Model returned {text}"
    if detail:
        return f"{text}: {detail}"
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
        hermes_home: Path | None = None,
        retire_profile: Callable[[Agent], None] | None = None,
        remember_topic: Callable[[Agent], None] | None = None,
        rename_topic: Callable[[Agent, str], None] | None = None,
    ) -> None:
        self.store_path = store_path
        self.session_path = session_path
        self.chat_id = chat_id
        self.user_ids = user_ids
        self.hermes_home = hermes_home
        self.install_profile = install_profile or (lambda _agent, _files: None)
        self.ensure_topic = ensure_topic or (lambda _agent: "")
        self.close_topic = close_topic or (lambda _agent: None)
        self.retire_profile = retire_profile or (lambda _agent: None)
        self.remember_topic = remember_topic or (lambda _agent: None)
        self.rename_topic = rename_topic or (lambda _agent, _previous: None)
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
        self.refresh()
        visible = [agent for agent in self.agents.values() if not agent.archived and agent.id != "captain-first-mate"]
        visible.sort(key=lambda agent: (agent.id != "general", agent.name.casefold(), agent.id))
        talked = load_agent_activity(self.hermes_home)
        rows = []
        for agent in visible:
            row = self.present(agent)
            row["last_talked_at"] = talked.get(agent.id, "")
            rows.append(row)
        return rows

    def avatar_folder(self) -> Path | None:
        if self.hermes_home is None:
            return None
        return self.hermes_home / "swarm-bot" / "avatars"

    def custom_avatar_path(self, agent_id: str) -> Path | None:
        folder = self.avatar_folder()
        if folder is None or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,48}", agent_id):
            return None
        for suffix in (".png", ".webp", ".jpg"):
            path = folder / f"{agent_id}{suffix}"
            if path.is_file():
                return path
        return None

    def present(self, agent: Agent) -> dict:
        row = agent.public()
        path = self.custom_avatar_path(agent.id)
        if path is not None:
            row["avatar"] = (
                f"<img class='agent-icon' src='/avatars/{path.name}?v={int(path.stat().st_mtime)}' alt=''>"
            )
        from hermes_swarm.hermes_transcript import latest_preview

        row["preview"] = latest_preview(self.hermes_home, agent)
        return row

    def save_avatar(self, agent_id: str, filename: str, payload: bytes) -> Path:
        if agent_id not in self.agents:
            raise AgentError("unknown agent")
        if len(payload) > 2_000_000 or len(payload) < 32:
            raise AgentError("Icon is empty or larger than 2 MB")
        suffix = Path(filename or "").suffix.lower()
        if payload.startswith(b"\x89PNG"):
            suffix = ".png"
        elif payload.startswith(b"\xff\xd8"):
            suffix = ".jpg"
        elif payload.startswith(b"RIFF") and b"WEBP" in payload[:16]:
            suffix = ".webp"
        if suffix not in {".png", ".webp", ".jpg", ".jpeg"}:
            raise AgentError("Icon must be PNG, WebP, or JPEG")
        if suffix == ".jpeg":
            suffix = ".jpg"
        folder = self.avatar_folder()
        if folder is None:
            raise AgentError("Icon storage is not configured")
        folder.mkdir(parents=True, exist_ok=True)
        for old in (".png", ".webp", ".jpg"):
            previous = folder / f"{agent_id}{old}"
            if previous.is_file():
                previous.unlink()
        path = folder / f"{agent_id}{suffix}"
        path.write_bytes(payload)
        path.chmod(0o644)
        _give_to_bot_owner(path)
        return path

    def clear_avatar(self, agent_id: str) -> None:
        folder = self.avatar_folder()
        if folder is None:
            return
        for suffix in (".png", ".webp", ".jpg"):
            path = folder / f"{agent_id}{suffix}"
            if path.is_file():
                path.unlink()

    def refresh(self) -> None:
        """Replace the in-memory list with the profiles installed on this host."""
        home = self.hermes_home
        if home is None or not (home / "profiles").is_dir():
            return
        previous = self.agents
        try:
            from hermes_swarm.paid_media import ensure_runtime

            ensure_runtime(home)
        except Exception:
            pass
        discovered = discover_agents(home)
        if not discovered:
            return
        topics = _topic_names(home / "telegram-topics.json")
        from hermes_swarm.bot_host import apply_topic_map

        for agent in discovered.values():
            old = previous.get(agent.id)
            if old and old.topic_id and not agent.topic_id:
                agent.topic_id = old.topic_id
        apply_topic_map(discovered, topics)
        changed = False
        for agent in discovered.values():
            if agent.archived or agent.topic_id:
                continue
            if agent.id == "general":
                agent.topic_id = "1"
                changed = True
                continue
            try:
                agent.topic_id = self.ensure_topic(agent) or ""
            except Exception:
                agent.topic_id = ""
            if agent.topic_id:
                self.remember_topic(agent)
                changed = True
        previous_open = {agent.id for agent in previous.values() if not agent.archived}
        open_ids = {agent.id for agent in discovered.values() if not agent.archived}
        self.agents = discovered
        if self.chat_id and (changed or previous_open != open_ids):
            self.save()

    def create(self, fields: dict) -> Agent:
        self.refresh()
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
        if agent.topic_id:
            self.remember_topic(agent)
        self.agents[agent.id] = agent
        self.save()
        return agent

    def update(self, agent_id: str, fields: dict) -> Agent:
        current = self.agents.get(agent_id)
        if current is None:
            raise AgentError("agent not found")
        previous_name = current.name
        current.name = str(fields.get("name") or current.name).strip()
        if "description" in fields:
            current.description = str(fields.get("description") or "").strip()
        if "instructions" in fields:
            current.instructions = str(fields.get("instructions") or "").strip()
        if "tools" in fields and fields.get("tools"):
            current.tools = list(fields["tools"])
        if fields.get("avatar_seed"):
            current.avatar_seed = str(fields["avatar_seed"])
        current.model = FLASH_MODEL
        validate_agent(current, {key: value for key, value in self.agents.items() if key != agent_id})
        files = profile_files(current)
        files.pop("config.yaml", None)
        self.install_profile(current, files)
        if not current.topic_id:
            current.topic_id = self.ensure_topic(current) or ""
        if current.name != previous_name:
            self.rename_topic(current, previous_name)
            self.remember_topic(current)
        self.agents[agent_id] = current
        self.save()
        return current

    def delete(self, agent_id: str, confirm: str) -> None:
        """Remove the Hermes profile and the Telegram topic. General stays."""
        current = self.agents.get(agent_id)
        if current is None:
            raise AgentError("agent not found")
        if agent_id == "general":
            raise AgentError("o HERDZ permanece")
        if confirm.strip() != current.name:
            raise AgentError("digite o nome do agente para deletar")
        self.close_topic(current)
        try:
            self.retire_profile(current)
        except Exception:
            pass
        self._forget_topic(current)
        self._remove_profile(current)
        self.agents.pop(agent_id, None)
        self.save()

    def archive(self, agent_id: str) -> Agent:
        self.refresh()
        current = self.agents.get(agent_id)
        if current is None:
            raise AgentError("agent not found")
        if agent_id == "general":
            raise AgentError("o HERDZ permanece")
        current.archived = True
        self.close_topic(current)
        try:
            self.retire_profile(current)
        except Exception:
            pass
        self._forget_topic(current)
        self._mark_archived(current)
        self.agents[agent_id] = current
        self.save()
        return current

    def _forget_topic(self, agent: Agent) -> None:
        home = self.hermes_home
        if home is None:
            return
        from hermes_swarm.bot_host import forget_topic

        forget_topic(home / "telegram-topics.json", agent)

    def _remove_profile(self, agent: Agent) -> None:
        home = self.hermes_home
        if home is None or agent.id in {"general", "default"}:
            return
        folder = (home / "profiles" / agent.id).resolve()
        base = (home / "profiles").resolve()
        if folder.parent != base or not folder.is_dir():
            return
        shutil.rmtree(folder)

    def _mark_archived(self, agent: Agent) -> None:
        home = self.hermes_home
        if home is None:
            return
        folder = home / "profiles" / agent.id
        if not folder.is_dir():
            return
        marker = folder / "ARCHIVED"
        marker.write_text("archived\n", encoding="utf-8")
        marker.chmod(0o600)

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
    timeout = 600

    def log_message(self, fmt: str, *args) -> None:
        return

    def _upload_limit(self) -> int:
        from hermes_swarm.attachments import PANEL_UPLOAD_LIMIT

        return PANEL_UPLOAD_LIMIT

    def _upload_too_large(self, length: int) -> None:
        from hermes_swarm.attachments import MAX_UPLOAD_FILE_BYTES

        if length <= 0 or length > self._upload_limit():
            limit_mb = MAX_UPLOAD_FILE_BYTES // (1024 * 1024)
            raise BotUIError(f"Upload too large (limit {limit_mb} MB)")

    def _run_log_secrets(self) -> list[str]:
        secrets = [str(getattr(self, "api_key", "") or "")]
        getter = getattr(self, "secret_values", None)
        if getter is not None:
            for name in ("GEMINI_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN"):
                try:
                    value = getter(name)
                except Exception:
                    value = ""
                if value:
                    secrets.append(str(value))
        return [item for item in secrets if item]

    def _error_payload(self, message: str, *, status: int | None = None) -> dict:
        payload: dict = {"error": public_error(message, self.api_key)}
        run_id = ""
        active = getattr(self, "_active_run", None)
        if isinstance(active, tuple) and len(active) == 2:
            run_id = str(active[1] or "")
        if not run_id:
            run_id = str(getattr(self, "_last_chat_run_id", "") or "")
        if run_id:
            payload["run_id"] = run_id
        if status:
            payload["status"] = status
        return payload

    def _run_log_view(self) -> None:
        from hermes_swarm.run_log import list_runs, load_run

        query = parse_qs(urlparse(self.path).query)
        agent_id = (query.get("agent") or [""])[0]
        if agent_id not in self.directory.agents:
            raise BotUIError("agent not found")
        home = getattr(self, "hermes_home", None)
        if home is None:
            self._json(200, {"runs": []})
            return
        run_id = (query.get("run") or [""])[0]
        message_id = (query.get("message") or [""])[0].strip()
        if not run_id and message_id:
            from hermes_swarm.hermes_transcript import load_panel_run_links

            run_id = load_panel_run_links(home, agent_id).get(message_id, "")
        if run_id:
            row = load_run(home, agent_id, run_id)
            if message_id and row:
                self._json(200, {"run": row, "run_id": run_id})
                return
            self._json(200, {"run": row, **({"run_id": run_id} if run_id else {})})
            return
        if message_id:
            self._json(200, {"run": None, "run_id": ""})
            return
        limit = int((query.get("limit") or ["10"])[0] or "10")
        self._json(200, {"runs": list_runs(home, agent_id, limit=min(max(limit, 1), 24))})

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
        cache: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        merged = dict(self._cors())
        for key, value in (extra or {}).items():
            merged[key] = value
        for key, value in merged.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _cors(self) -> dict[str, str]:
        from hermes_swarm.public_origin import cors_headers

        return cors_headers(self.headers.get("Origin") or "")

    def _serve_avatar(self, filename: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,48}\.(png|webp|jpg)", filename):
            self._send(404, b"not found", "text/plain")
            return
        folder = self.directory.avatar_folder()
        path = (folder / filename) if folder is not None else None
        if path is None or not path.is_file():
            self._send(404, b"not found", "text/plain")
            return
        kind = {"png": "image/png", "webp": "image/webp", "jpg": "image/jpeg"}[path.suffix[1:]]
        self._send(200, path.read_bytes(), kind)

    def _save_agent_icon(self, agent_id: str) -> None:
        from hermes_swarm.attachments import parse_chat_upload

        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 2_500_000:
            raise AgentError("Icon is empty or larger than 2 MB")
        _fields, files = parse_chat_upload(self.headers.get("Content-Type", ""), self.rfile.read(length))
        if not files:
            raise AgentError("Choose an icon file")
        name, payload = files[0]
        self.directory.save_avatar(agent_id, name, payload)
        shown = self.directory.present(self.directory.agents[agent_id])
        self._json(200, {"agent": shown, "avatar": shown["avatar"]})

    def _json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
        if getattr(self, "_sse_open", False):
            message = str(payload.get("error") or "") if isinstance(payload, dict) else ""
            try:
                self._sse_event("error", {"error": message or "chat failed"})
            except Exception:
                return
            return
        self._send(status, json.dumps(payload).encode(), "application/json", extra)

    def _open_sse(self) -> None:
        if getattr(self, "_sse_open", False):
            return
        self._sse_open = True
        self._sse_lock = threading.Lock()
        self._sse_stop = threading.Event()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in self._cors().items():
            self.send_header(key, value)
        self.end_headers()
        self._sse_raw(b": ping\n\n")

        def beat() -> None:
            while not self._sse_stop.wait(10):
                try:
                    self._sse_raw(b": ping\n\n")
                except Exception:
                    return

        threading.Thread(target=beat, daemon=True).start()

    def _sse_raw(self, data: bytes) -> None:
        if getattr(self, "_sse_gone", False):
            return
        try:
            lock = getattr(self, "_sse_lock", None)
            if lock is None:
                self.wfile.write(data)
                self.wfile.flush()
                return
            with lock:
                self.wfile.write(data)
                self.wfile.flush()
        except Exception:
            self._sse_gone = True

    def _sse_event(self, name: str, payload: dict) -> None:
        if not re.fullmatch(r"[a-z]{1,20}", name):
            return
        body = json.dumps(payload, ensure_ascii=False)
        self._sse_raw(f"event: {name}\ndata: {body}\n\n".encode())

    def _apply_stream_event(self, info: dict, progress: str, model: str, profile: str, home, secrets) -> None:
        from hermes_swarm.run_log import add_step, close_tool_step
        from hermes_swarm.stream_reply import tool_status_label

        kind = str(info.get("kind") or "")
        now = time.time()
        if kind == "text" and info.get("text"):
            self._write_progress(progress, "typing", partial=str(info["text"]), model=model, event_at=now)
            self._sse_event("delta", {"text": str(info["text"])})
            return
        if kind == "tool":
            name = str(info.get("name") or "tool")
            phase = str(info.get("phase") or "started")
            clocks = getattr(self, "_tool_clock", None)
            if clocks is None:
                clocks = {}
                self._tool_clock = clocks
            if phase == "started":
                clocks[name] = now
                if home is not None and progress:
                    add_step(home, profile, progress, name, "running", detail=str(info.get("preview") or name)[:240], ms=0, secrets=secrets)
            elif phase in {"completed", "failed"} and home is not None and progress:
                started = float(clocks.get(name) or now)
                try:
                    reported = float(info.get("duration") or 0)
                except (TypeError, ValueError):
                    reported = 0.0
                ms = reported * 1000 if reported > 0 else max(0.0, now - started) * 1000
                close_tool_step(
                    home,
                    profile,
                    progress,
                    name,
                    "error" if phase == "failed" or info.get("error") else "ok",
                    started=started,
                    ended=now,
                    ms=ms,
                    secrets=secrets,
                )
            self._live_tool = name
            label = tool_status_label(name, max(0.0, now - float(clocks.get(name) or now)))
            self._write_progress(
                progress,
                "tool",
                detail=name,
                tool=name,
                label=label,
                started=clocks.get(name) or now,
                event_at=now,
                model=model,
            )
            self._sse_event(
                "status",
                {
                    "phase": "tool",
                    "tool": name,
                    "tool_phase": phase,
                    "label": label,
                    "started": clocks.get(name) or now,
                    "event_at": now,
                },
            )
            return
        if kind == "approval":
            summary = str(info.get("summary") or "This action needs approval.")
            self._write_progress(
                progress,
                "approval",
                detail=str(info.get("tool") or "approval"),
                tool=str(info.get("tool") or ""),
                label="Waiting for approval",
                event_at=now,
                approval={
                    "run_id": str(info.get("run_id") or ""),
                    "summary": summary,
                    "choices": list(info.get("choices") or ["once", "deny"]),
                    "timeout": int(info.get("timeout") or 300),
                },
                model=model,
            )
            self._sse_event(
                "approval",
                {
                    "run_id": str(info.get("run_id") or ""),
                    "summary": summary,
                    "choices": list(info.get("choices") or ["once", "deny"]),
                    "timeout": int(info.get("timeout") or 300),
                    "tool": str(info.get("tool") or ""),
                },
            )
            return
        if kind == "status":
            run_id = str(info.get("run_id") or "")
            if run_id:
                self._bind_gateway_run(progress, profile, run_id)
            self._write_progress(progress, "thinking", label=str(info.get("label") or "Thinking"), event_at=now, model=model)
            self._sse_event("status", {"phase": "thinking", "label": str(info.get("label") or "Thinking"), "event_at": now, "run_id": run_id})
            return
        if kind == "steered":
            self._sse_event("steer", {"text": str(info.get("text") or "")})
            return
        if kind == "notice":
            label = str(info.get("label") or "")
            self._write_progress(progress, "notice", label=label, event_at=now, model=model)
            self._sse_event("status", {"phase": "notice", "label": label, "event_at": now})
            return
        if kind == "terminal":
            pending = [str(item) for item in (info.get("pending_steer") or []) if str(item).strip()]
            if pending:
                self._note_pending_steer(progress, pending)
                self._sse_event("steer", {"pending_steer": pending})

    def _close_sse(self) -> None:
        stop = getattr(self, "_sse_stop", None)
        if stop is not None:
            stop.set()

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
        token = _cookie(self.headers.get("Cookie") or "")
        username = read_session(self.secret, token)
        issued = int(token.split(".")[1])
        if issued < self._session_cutoff():
            raise BotUIError("sign in required")
        return username

    def _session_cutoff(self) -> int:
        path = getattr(self, "session_revoke_path", None)
        if path is None:
            return 0
        file_path = Path(path)
        if not file_path.is_file():
            return 0
        try:
            return int(file_path.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            return 0

    def _revoke_sessions(self, issued: int) -> None:
        path = getattr(self, "session_revoke_path", None)
        if path is None:
            return
        file_path = Path(path)
        cutoff = max(self._session_cutoff(), int(issued) + 1)
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(f"{cutoff}\n", encoding="utf-8")
            file_path.chmod(0o600)
            _give_to_bot_owner(file_path)
        except OSError:
            return

    def _account(self) -> dict[str, str]:
        username = self._user()
        name = username[:1].upper() + username[1:] if username else ""
        payload = {"username": username, "name": name}
        emails = sorted(self._allowed_emails())
        if len(emails) == 1:
            payload["email"] = emails[0]
        return payload

    def _logout(self) -> None:
        from hermes_swarm.public_origin import request_is_https, session_cookie

        token = _cookie(self.headers.get("Cookie") or "")
        try:
            read_session(self.secret, token)
            self._revoke_sessions(int(token.split(".")[1]))
        except (BotUIError, ValueError):
            pass
        self._json(
            200,
            {"ok": True},
            {"Set-Cookie": session_cookie("", https=request_is_https(self.headers), clear=True)},
        )

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/mcp" or path.startswith("/captains"):
            from hermes_swarm.hub_http import dispatch_hub

            dispatch_hub(self, "GET")
            return
        if path == "/oauth/google/gmail/start":
            self._gmail_browser_start()
            return
        if path == "/oauth/google/start":
            self._herdz_google_start()
            return
        if path == "/oauth/google/drive/start":
            self._drive_browser_start()
            return
        if path == "/oauth/google/callback":
            state = (parse_qs(urlparse(self.path).query).get("state") or [""])[0]
            if state.startswith("hd_"):
                self._drive_browser_finish()
                return
            if state.startswith("hl_"):
                self._herdz_google_finish()
                return
            if state.startswith("hg_"):
                self._gmail_browser_finish()
                return
            self._google_callback()
            return
        if path.startswith("/oauth/mcp/") and path.endswith("/callback"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[:2] == ["oauth", "mcp"]:
                self._mcp_oauth_callback(parts[2])
                return
        if path == "/oauth/callback":
            self._dcr_callback()
            return
        if path == "/api/me":
            self._guard(lambda: self._json(200, self._account()))
            return
        if path == "/api/access":
            self._guard(self._access_view)
            return
        if path == "/api/agents/status":
            self._guard(self._agent_status)
            return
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
        if path == "/api/settings":
            self._guard(self._settings_view)
            return
        if path == "/api/hermes-skills/preview":
            self._guard(self._hermes_skills_preview)
            return
        if path == "/api/hermes-skills/compare":
            self._guard(self._hermes_skills_compare)
            return
        if path == "/api/hermes-skills":
            self._guard(self._hermes_skills_view)
            return
        if path == "/api/mcp-tokens":
            from hermes_swarm.hub_http import panel_tokens_view

            self._guard(lambda: panel_tokens_view(self))
            return
        if path == "/api/captains":
            from hermes_swarm.hub_http import panel_captains_view

            self._guard(lambda: panel_captains_view(self))
            return
        if path == "/api/costs/summary":
            self._guard(self._costs_summary)
            return
        if path == "/api/costs/logs":
            self._guard(self._costs_logs)
            return
        if path == "/api/captain/queue":
            self._captain_cockpit_get("queue")
            return
        if path == "/api/captain/skills":
            self._captain_cockpit_get("skills")
            return
        if path == "/api/captain/memories":
            self._captain_cockpit_get("memories")
            return
        if path == "/api/captain/mission-memory":
            self._captain_mission_memory_get()
            return
        if path == "/api/captain/ws/pty":
            self._captain_pty()
            return
        if path == "/api/captain/events":
            self._captain_cockpit_get("events")
            return
        if path == "/api/captain/results":
            self._captain_cockpit_get("results")
            return
        if path == "/api/captain/alerts":
            self._captain_cockpit_get("alerts")
            return
        if path == "/api/captain/handoff":
            self._captain_cockpit_get("handoff")
            return
        if path == "/api/captain/model":
            self._captain_cockpit_get("model")
            return
        if path == "/api/captain/lane":
            self._captain_cockpit_get("lane")
            return
        if path == "/api/captain/orchestration":
            self._captain_cockpit_get("orchestration")
            return
        if path == "/api/captain/lanes" or path.startswith("/api/captain/"):
            self._captain_get(path)
            return
        if path == "/api/agent-panel":
            self._guard(self._agent_panel)
            return
        if path == "/api/agent-panel/file":
            self._guard(self._agent_panel_file)
            return
        if path == "/api/run-log":
            self._guard(self._run_log_view)
            return
        if path == "/api/swarms":
            self._guard(self._swarms_view)
            return
        if path == "/api/swarm":
            self._guard(self._swarm_view)
            return
        if path == "/api/council":
            self._guard(self._council_view)
            return
        if path == "/api/council/models":
            self._guard(self._council_models)
            return
        if path == "/api/council/presets":
            self._guard(self._council_presets)
            return
        if path == "/api/transcript":
            self._guard(self._transcript)
            return
        if path == "/api/conversations":
            self._guard(self._conversations)
            return
        if path in {"/api/conversations/new", "/api/conversations/rename", "/api/conversations/delete"}:
            self._json(405, {"error": "method not allowed"})
            return
        if path == "/api/chat/progress":
            self._guard(self._chat_progress)
            return
        if path == "/api/health-status":
            self._guard(self._health_status)
            return
        if path == "/api/artifacts/file":
            self._guard(self._artifact_file)
            return
        if path == "/api/refs":
            self._guard(self._refs_list)
            return
        if path.startswith("/api/refs/") and path.endswith("/image"):
            self._guard(lambda: self._refs_image(path))
            return
        if path == "/api/attachments/browse":
            self._guard(self._attachments_browse)
            return
        if path == "/api/attachments/file":
            self._guard(self._attachments_file)
            return
        if path == "/api/media/civitai/file":
            self._guard(self._civitai_file)
            return
        if path == "/api/media/file":
            self._guard(self._media_file)
            return
        if path == "/api/media/zip":
            self._guard(self._media_zip)
            return
        if path == "/api/media/batch":
            self._guard(self._media_batch)
            return
        if path == "/api/media/live":
            self._guard(self._media_live)
            return
        if path == "/api/link-store":
            self._guard(self._link_store_get)
            return
        if path == "/api/loras":
            self._guard(self._loras_get)
            return
        if path == "/api/attachments/archive":
            self._guard(self._attachments_archive)
            return
        if path == "/api/connections":
            self._guard(lambda: self._json(200, self._connections_view()))
            return
        if path == "/api/connections/github":
            self._guard(self._github_status)
            return
        if path == "/api/connections/github/device":
            self._guard(self._github_device_poll)
            return
        if path == "/api/nous/apps":
            self._guard(self._nous_apps)
            return
        if path == "/api/nous/status":
            self._guard(self._nous_status)
            return
        if path == "/api/models":
            self._guard(lambda: self._json(200, self._models_view()))
            return
        if path == "/api/usage/export.csv":
            self._guard(self._usage_export)
            return
        if path == "/api/usage":
            self._guard(self._usage_view)
            return
        if path == "/api/usage/today":
            self._guard(self._usage_today)
            return
        if path == "/api/runpod/status":
            self._guard(self._runpod_mode_status)
            return
        if path == "/api/runpod/keep-running":
            self._guard(self._runpod_keep_running_get)
            return
        if path == "/api/context/status":
            self._guard(self._context_status)
            return
        if path == "/api/ui-reverse":
            self._guard(lambda: self._json(200, self._study_view()))
            return
        if path == "/api/paid-media" or path.startswith("/api/paid-media/"):
            self._paid_media_get(path)
            return
        if path == "/api/secrets":
            self._secrets_get()
            return
        if path == "/api/tools/creative-studio" or path.startswith("/api/tools/creative-studio/"):
            self._creative_studio_get(path)
            return
        if path == "/api/self-evolve/proposals":
            self._self_evolve_get()
            return
        if path == "/api/ui-reverse/BUILD.md":
            self._ui_reverse_download()
            return
        if path == "/version":
            self._send(200, json.dumps({"build": self._asset_build()}).encode(), "application/json", cache=_SHELL_CACHE)
            return
        if path == "/manifest.webmanifest":
            self._file("manifest.webmanifest", "application/manifest+json")
            return
        if path in {"/", "/index.html"}:
            self._send(200, self._index_body(), "text/html; charset=utf-8", cache=_SHELL_CACHE)
            return
        name = path.lstrip("/")
        if name in {"assets/avatar-star.webp", "assets/cadu-logo.webp", "assets/herdz-logo.webp"}:
            self._file(name, "image/webp", cache="no-store")
            return
        if name.startswith("avatars/") and name.count("/") == 1:
            try:
                self._user()
            except BotUIError as exc:
                self._json(401, {"error": str(exc)})
                return
            self._serve_avatar(name.split("/", 1)[1])
            return
        if name in {"app.css", "app.js", "intake.js", "sw.js", "icon-192.png", "icon-512.png"}:
            kind = "text/css" if name.endswith(".css") else "application/javascript" if name.endswith(".js") else "image/png"
            cache = _SHELL_CACHE if name == "sw.js" else "no-store"
            self._file(name, kind, cache=cache)
            return
        vendor = {
            "vendor/xterm/xterm.js": "application/javascript",
            "vendor/xterm/xterm.css": "text/css",
            "vendor/xterm/addon-fit.js": "application/javascript",
        }
        if name in vendor:
            self._file(name, vendor[name], cache="public, max-age=86400")
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/mcp" or path.startswith("/captains/"):
            from hermes_swarm.hub_http import dispatch_hub

            dispatch_hub(self, "POST")
            return
        try:
            if path == "/api/login":
                self._login()
                return
            if path == "/api/ask":
                self._ask()
                return
            if path in {
                "/api/captain/pause",
                "/api/captain/resume",
                "/api/captain/refresh",
                "/api/captain/sync",
                "/api/captain/compact",
                "/api/captain/skills/reload",
                "/api/captain/handoff",
                "/api/captain/model",
                "/api/captain/reload",
            }:
                self._captain_post(path)
                return
            if path == "/api/captain/lanes" or path.startswith("/api/captain/"):
                self._captain_post(path)
                return
            if path == "/api/logout":
                self._logout()
                return
            self._user()
            if path == "/api/gateway-restart/ack":
                self._clear_restart()
                self._json(200, {"ok": True, "restart_needed": False})
                return
            if path == "/api/agents":
                agent = self.directory.create(self._read_json())
                self._json(201, {"agent": agent.public()})
                return
            if path == "/api/model":
                body = self._read_json()
                model = str(body.get("model") or "")
                key = str(body.get("session") or "panel")
                provider = str(body.get("provider") or "")
                set_session_model(self.directory.sessions, key, model)
                self._remember_model_provider(model, provider)
                home = getattr(self, "hermes_home", None) or self.directory.hermes_home
                if home is not None and key.startswith("panel:"):
                    agent_id = key.split(":", 1)[1]
                    from hermes_swarm.agent_models import load_agent_models, save_agent_models
                    from hermes_swarm.model_catalog import valid_model_id

                    if agent_id in self.directory.agents and valid_model_id(model):
                        saved = load_agent_models(home, agent_id)
                        save_agent_models(
                            home,
                            agent_id,
                            principal=model,
                            qa=str(saved.get("qa") or ""),
                            qa_enabled=bool(saved.get("qa_enabled")),
                            qa_rounds=int(saved.get("qa_rounds") or 1),
                        )
                self.directory.save()
                self._json(200, {"model": model, "note": model_reply(model)})
                return
            if path == "/api/models/favorites":
                self._save_model_favorites()
                return
            if path == "/api/models/force-provider":
                self._save_force_provider()
                return
            if path == "/api/usage/settings":
                self._save_usage_settings()
                return
            if path == "/api/media/generate":
                self._media_generate()
                return
            if path == "/api/connections/provider-key":
                self._save_provider_key()
                return
            if path == "/api/runpod/keep-running":
                try:
                    self._user()
                    self._runpod_keep_running_set()
                except BotUIError as exc:
                    self._json(400 if "keep_running" in str(exc) else 401, {"error": str(exc)})
                return
            if path == "/api/runpod/start":
                try:
                    self._user()
                    self._runpod_mode_start()
                except BotUIError as exc:
                    self._json(400 if "Confirm start" in str(exc) or "not connected" in str(exc) else 401, {"error": str(exc)})
                return
            if path == "/api/chat":
                self._chat()
                return
            if path in {"/api/conversations/new", "/api/conversations", "/api/conversations/rename", "/api/conversations/delete"}:
                self._conversation_manage(path)
                return
            if path == "/api/chat/approval":
                self._chat_approval()
                return
            if path == "/api/access":
                self._access_save()
                return
            if path == "/api/council/presets":
                self._save_council_preset()
                return
            if path == "/api/transcribe":
                self._transcribe()
                return
            if path == "/api/chat/steer":
                self._chat_steer()
                return
            if path == "/api/chat/cancel":
                self._chat_cancel()
                return
            if path == "/api/transcript/delete":
                self._transcript_delete()
                return
            if path == "/api/transcript/clear":
                self._transcript_clear()
                return
            if path == "/api/context/compact":
                self._context_compact()
                return
            if path == "/api/context/settings":
                self._context_settings()
                return
            if path == "/api/context/search":
                self._context_search()
                return
            if path == "/api/attachments":
                self._stage_upload()
                return
            if path == "/api/refs":
                self._refs_save()
                return
            if path.startswith("/api/refs/") and path.endswith("/delete"):
                self._refs_delete(path.split("/")[3])
                return
            if path == "/api/ui-reverse":
                self._ui_reverse_upload()
                return
            if path == "/api/ui-reverse/config":
                self._save_ui_reverse_config()
                return
            if path == "/api/paid-media" or path.startswith("/api/paid-media/"):
                self._paid_media_post(path)
                return
            if path == "/api/secrets":
                self._secrets_post()
                return
            if path == "/api/tools/creative-studio" or path.startswith("/api/tools/creative-studio/"):
                self._creative_studio_post(path)
                return
            if path == "/api/self-evolve/proposals" or path.startswith("/api/self-evolve/proposals/"):
                self._self_evolve_post(path)
                return
            if path == "/api/settings":
                self._save_settings()
                return
            if path == "/api/hermes-skills":
                self._save_hermes_skill()
                return
            if path == "/api/mcp-tokens":
                from hermes_swarm.hub_http import panel_tokens_create

                panel_tokens_create(self)
                return
            if path == "/api/captains/dispatch":
                from hermes_swarm.hub_http import panel_captains_dispatch

                panel_captains_dispatch(self)
                return
            if path == "/api/agent-panel":
                self._agent_panel_action()
                return
            if path == "/api/command":
                body = self._read_json()
                reply = self.directory.command(str(body.get("text") or ""), str(body.get("session") or "telegram"), True)
                self._json(200, {"reply": reply or ""})
                return
            if path == "/api/connections":
                self._add_connection()
                return
            if path == "/api/connections/github/device":
                self._github_device_start()
                return
            if path == "/api/connections/github/pat":
                self._github_use_pat()
                return
            if path == "/api/connections/github/disconnect":
                self._github_disconnect()
                return
            if path == "/api/connections/github/author":
                self._github_author()
                return
            if path == "/api/nous/connect":
                self._nous_connect()
                return
            if path == "/api/chat/connected-note":
                self._connected_note()
                return
            if path == "/api/nous/disconnect":
                self._nous_disconnect()
                return
            if path == "/api/nous/grant":
                self._nous_grant()
                return
            if path == "/api/google-accounts/grant":
                self._google_account_grant()
                return
            if path == "/api/google-accounts/disconnect":
                self._google_account_disconnect()
                return
            if path == "/api/connections/google-client":
                self._save_google_client()
                return
            if path == "/api/connections/telegram-secrets":
                self._save_telegram_secrets()
                return
            if path == "/api/link-store":
                self._link_store_post()
                return
            if path == "/api/loras":
                self._loras_post()
                return
            if path == "/api/loras/upload":
                self._loras_upload()
                return
            if self._connection_action(path):
                return
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:2] == ["api", "loras"] and parts[3] == "identity":
                self._loras_identity(parts[2])
                return
            if len(parts) == 4 and parts[:2] == ["api", "mcp-tokens"] and parts[3] == "revoke":
                from hermes_swarm.hub_http import panel_tokens_revoke

                panel_tokens_revoke(self, parts[2])
                return
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "archive":
                agent = self.directory.archive(parts[2])
                self._json(200, {"agent": agent.public()})
                return
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "delete":
                body = self._read_json()
                self.directory.delete(parts[2], str(body.get("confirm") or ""))
                self._json(200, {"deleted": parts[2]})
                return
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "avatar":
                self.directory.clear_avatar(parts[2])
                agent = self.directory.update(parts[2], {"avatar_seed": f"{parts[2]}-{int(time.time())}"})
                shown = self.directory.present(agent)
                self._json(200, {"agent": shown, "avatar": shown["avatar"]})
                return
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "avatar-file":
                self._save_agent_icon(parts[2])
                return
            self._json(404, {"error": "not found"})
        except (AgentError, BotUIError, AttachmentError, ConnectionError, RuntimeError, UiReverseError, CatalogError, json.JSONDecodeError) as exc:
            self._json(400, self._error_payload(str(exc)))
        except Exception as exc:
            from hermes_swarm.github_connect import GitHubConnectError

            if isinstance(exc, GitHubConnectError):
                self._json(400, self._error_payload(str(exc)))
                return
            raise

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path == "/mcp":
            from hermes_swarm.hub_http import dispatch_hub

            dispatch_hub(self, "DELETE")
            return
        if path.startswith("/api/captain/lanes/"):
            self._captain_delete(path)
            return
        if path.startswith("/api/refs/"):
            try:
                self._user()
            except BotUIError as exc:
                self._json(401, {"error": str(exc)})
                return
            self._refs_delete(path.split("/")[3] if len(path.split("/")) == 4 else "")
            return
        if path.startswith("/api/secrets/"):
            self._secrets_delete(path.split("/", 3)[-1])
            return
        if path.startswith("/api/tools/creative-studio/presets/"):
            self._creative_studio_delete(path.rsplit("/", 1)[-1])
            return
        self._send(404, b"not found", "text/plain")

    def do_OPTIONS(self) -> None:
        self._send(204, b"", "text/plain")

    def do_PATCH(self) -> None:
        try:
            self._user()
            parts = urlparse(self.path).path.strip("/").split("/")
            if len(parts) != 3 or parts[:2] != ["api", "agents"]:
                self._json(404, {"error": "not found"})
                return
            agent = self.directory.update(parts[2], self._read_json())
            self._json(200, {"agent": agent.public()})
        except (AgentError, BotUIError, RuntimeError, json.JSONDecodeError) as exc:
            self._json(400, self._error_payload(str(exc)))

    def _study_home(self) -> Path:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("study output is not configured")
        return home

    def _reconcile_study_state(self) -> str:
        from hermes_swarm.study_activity import reconcile_stale_study

        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            return ""
        reason = reconcile_stale_study(home, self.study_state)
        if not reason:
            return ""
        try:
            from hermes_swarm.run_log import add_step, begin_run
            import secrets as sec

            run_id = sec.token_hex(16)
            begin_run(home, "ui-reverse", run_id, model="", message="study reconcile")
            add_step(home, "ui-reverse", run_id, "study", "error", error=reason, detail="orphan cleared")
        except Exception:
            pass
        print(f"panel study reconcile {reason}", file=sys.stderr)
        return reason

    def _self_evolve_home(self) -> Path:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("self-evolve home is not configured")
        return Path(home)

    def _self_evolve_get(self) -> None:
        from hermes_swarm.self_evolve import SelfEvolveError, list_proposals

        try:
            self._user()
            self._json(200, list_proposals(self._self_evolve_home()))
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except SelfEvolveError as exc:
            self._json(400, {"error": str(exc)})

    def _self_evolve_post(self, path: str) -> None:
        from hermes_swarm.self_evolve import SelfEvolveError, approve_proposal, create_proposal, reject_proposal, verify_proposal

        try:
            self._user()
            home = self._self_evolve_home()
            body = self._read_json()
            if path == "/api/self-evolve/proposals":
                self._json(200, {"proposal": create_proposal(home, body)})
                return
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:3] == ["api", "self-evolve", "proposals"]:
                proposal_id, action = parts[3], parts[4]
                if action == "verify":
                    self._json(200, {"proposal": verify_proposal(home, proposal_id)})
                    return
                if action == "approve":
                    self._json(200, {"proposal": approve_proposal(home, proposal_id, confirm_deploy=bool(body.get("confirm_deploy")))})
                    return
                if action == "reject":
                    self._json(200, {"proposal": reject_proposal(home, proposal_id, str(body.get("reason") or ""))})
                    return
            self._json(404, {"error": "not found"})
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except SelfEvolveError as exc:
            self._json(400, {"error": str(exc)})
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid JSON"})

    def _creative_home(self) -> Path:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("creative studio home is not configured")
        return Path(home)

    def _creative_studio_get(self, path: str) -> None:
        from hermes_swarm.creative_studio import CreativeStudioError, list_library, load_presets

        try:
            self._user()
            home = self._creative_home()
            query = parse_qs(urlparse(self.path).query)
            if path == "/api/tools/creative-studio/library":
                self._json(200, list_library(home, source=(query.get("source") or ["all"])[0], limit=int((query.get("limit") or ["40"])[0] or 40)))
                return
            if path == "/api/tools/creative-studio/presets":
                self._json(200, {"presets": load_presets(home)})
                return
            self._json(404, {"error": "not found"})
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except CreativeStudioError as exc:
            self._json(400, {"error": str(exc)})
        except ValueError:
            self._json(400, {"error": "invalid query"})

    def _creative_studio_post(self, path: str) -> None:
        from hermes_swarm.creative_studio import CreativeStudioError, preview_image, process_batch, upsert_preset

        try:
            self._user()
            home = self._creative_home()
            body = self._read_json()
            if path == "/api/tools/creative-studio/preview":
                self._json(200, preview_image(home, str(body.get("media_path") or ""), body))
                return
            if path == "/api/tools/creative-studio/process":
                paths = body.get("media_paths") if isinstance(body.get("media_paths"), list) else []
                self._json(
                    200,
                    process_batch(
                        home,
                        media_paths=[str(item) for item in paths],
                        source=str(body.get("source") or ""),
                        latest=int(body.get("latest") or 0),
                        params=body,
                        preset_id=str(body.get("preset_id") or body.get("preset") or ""),
                    ),
                )
                return
            if path == "/api/tools/creative-studio/presets":
                self._json(200, {"preset": upsert_preset(home, body), "ok": True})
                return
            self._json(404, {"error": "not found"})
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except CreativeStudioError as exc:
            self._json(400, {"error": str(exc)})
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid JSON"})

    def _creative_studio_delete(self, preset_id: str) -> None:
        from hermes_swarm.creative_studio import CreativeStudioError, delete_preset

        try:
            self._user()
            self._json(200, delete_preset(self._creative_home(), preset_id))
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except CreativeStudioError as exc:
            self._json(400, {"error": str(exc)})

    def _secrets_home(self) -> Path | None:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        return Path(home) if home is not None else None

    def _secrets_get(self) -> None:
        from hermes_swarm.secrets_vault import VaultError, list_secrets

        try:
            self._user()
            self._json(200, list_secrets(self._secrets_home()))
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except VaultError as exc:
            self._json(400, {"error": str(exc)})

    def _secrets_post(self) -> None:
        from hermes_swarm.secrets_vault import VaultError, list_secrets, save_secret

        try:
            self._user()
            body = self._read_json()
            saved = save_secret(str(body.get("name") or ""), str(body.get("value") or ""), self._secrets_home())
            view = list_secrets(self._secrets_home())
            view["saved"] = saved
            self._json(200, view)
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except VaultError as exc:
            self._json(400, {"error": str(exc)})
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid JSON"})

    def _secrets_delete(self, name: str) -> None:
        from hermes_swarm.secrets_vault import VaultError, delete_secret, list_secrets

        try:
            self._user()
            deleted = delete_secret(name, self._secrets_home())
            view = list_secrets(self._secrets_home())
            view["deleted"] = deleted
            self._json(200, view)
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except VaultError as exc:
            self._json(400, {"error": str(exc)})

    def _paid_media_home(self) -> Path:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("paid media home is not configured")
        return Path(home)

    def _read_paid_media_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length > 5_000_000:
            raise BotUIError("request is too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode() or "{}")
        if not isinstance(data, dict):
            raise BotUIError("expected an object")
        return data

    def _paid_media_get(self, path: str) -> None:
        from hermes_swarm.paid_media import PaidMediaError, panel_snapshot

        try:
            self._user()
            home = self._paid_media_home()
            if path in {"/api/paid-media", "/api/paid-media/status"}:
                self._json(200, panel_snapshot(home))
                return
            if path == "/api/paid-media/creatives/library":
                from hermes_swarm.paid_media import list_creative_library

                self._json(200, list_creative_library(home))
                return
            self._json(404, {"error": "not found"})
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except PaidMediaError as exc:
            self._json(400, {"error": str(exc)})

    def _paid_media_post(self, path: str) -> None:
        from hermes_swarm.paid_media import (
            PaidMediaError,
            collect_cycle,
            fetch_sheet_csv,
            import_gam_csv,
            import_gam_snapshot,
            load_config,
            panel_snapshot,
            save_config,
            set_comparison_status,
            update_scope,
        )

        try:
            self._user()
            home = self._paid_media_home()
            body = self._read_paid_media_json()
            if path == "/api/paid-media/collect":
                self._json(200, collect_cycle(home, opener=getattr(self, "urlopen", None)))
                return
            if path == "/api/paid-media/gam/import":
                csv_text = str(body.get("csv") or body.get("text") or "")
                url = str(body.get("url") or "").strip()
                sheet_id = str(body.get("sheet_id") or "").strip()
                snapshot = body.get("snapshot")
                if csv_text:
                    imported = import_gam_csv(home, csv_text, source="csv")
                elif isinstance(snapshot, dict):
                    imported = import_gam_snapshot(home, snapshot)
                else:
                    cfg = load_config(home)
                    ident = sheet_id or str(cfg.get("gam_sheet_id") or "")
                    if url:
                        request_url = url
                        from urllib.request import Request

                        opener = getattr(self, "urlopen", urllib.request.urlopen)
                        try:
                            with opener(Request(request_url, headers={"User-Agent": "HERDZ-PaidMedia/1.0"}), timeout=30) as response:
                                raw = response.read()
                        except Exception as exc:
                            raise PaidMediaError("GAM sheet is not readable") from exc
                        csv_text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                    else:
                        csv_text = fetch_sheet_csv(ident, opener=getattr(self, "urlopen", None))
                    imported = import_gam_csv(home, csv_text, source="sheet")
                view = panel_snapshot(home)
                view["imported"] = imported
                self._json(200, view)
                return
            if path == "/api/paid-media/config":
                saved = save_config(
                    home,
                    body,
                    confirm_live=bool(body.get("confirm_live")),
                    approval_phrase=str(body.get("approval_phrase") or ""),
                )
                view = panel_snapshot(home)
                view["saved"] = {
                    "shadow_mode": saved.get("shadow_mode"),
                    "max_daily_budget_usd": saved.get("max_daily_budget_usd"),
                    "max_budget_increase_pct": saved.get("max_budget_increase_pct"),
                }
                self._json(200, view)
                return
            if path == "/api/paid-media/scope":
                update_scope(
                    home,
                    campaign_id=str(body.get("campaign_id") or ""),
                    account_id=str(body.get("account_id") or ""),
                    enabled=bool(body.get("enabled", True)),
                )
                self._json(200, panel_snapshot(home))
                return
            if path == "/api/paid-media/recommendation":
                row = set_comparison_status(home, str(body.get("id") or ""), str(body.get("comparison_status") or body.get("status") or ""))
                view = panel_snapshot(home)
                view["updated"] = row
                self._json(200, view)
                return
            if path == "/api/paid-media/creatives/stage":
                from hermes_swarm.paid_media import stage_creative_test

                self._json(200, stage_creative_test(home, body, opener=getattr(self, "urlopen", None)))
                return
            self._json(404, {"error": "not found"})
        except BotUIError as exc:
            self._json(401 if "sign in" in str(exc) else 400, {"error": str(exc)})
        except PaidMediaError as exc:
            self._json(400, {"error": str(exc)})
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid JSON"})

    def _study_view(self) -> dict:
        state = getattr(self, "study_state", None) or {"state": "idle"}
        view = {
            "state": state.get("state") or "idle",
            "screens": state.get("screens", 0),
            "skipped": state.get("skipped") or [],
            "reason_model": state.get("reason_model") or "",
            "vision_model": state.get("vision_model") or VISION_MODEL,
            "review_model": state.get("review_model") or "",
            "reasoning_effort": state.get("reasoning_effort") or "",
            "summary": state.get("summary") or "",
            "config": self._study_options(),
            "download": "/api/ui-reverse/BUILD.md" if state.get("state") == "ready" else "",
        }
        if state.get("error"):
            view["error"] = str(state["error"])[:240]
        return view

    def _ui_reverse_download(self) -> None:
        try:
            self._user()
        except BotUIError as exc:
            self._json(401, {"error": str(exc)})
            return
        home = self._study_home()
        path = (home / "ui-reverse" / "out" / "panel-latest" / "BUILD.md").resolve()
        root = (home / "ui-reverse" / "out").resolve()
        if root not in path.parents or not path.is_file():
            self._json(404, {"error": "BUILD.md is not ready"})
            return
        self._send(200, path.read_bytes(), "text/markdown; charset=utf-8", {"Content-Disposition": 'attachment; filename="BUILD.md"'})

    def _ui_reverse_upload(self) -> None:
        from hermes_swarm.ui_reverse_inbox import parse_upload, write_upload

        length = int(self.headers.get("Content-Length") or "0")
        self._upload_too_large(length)
        body = self.rfile.read(length)
        query = parse_qs(urlparse(self.path).query)
        requested = (query.get("model") or [""])[0]
        options = self._study_options()
        if requested:
            options["reason_model"] = requested
        options["vision_model"] = (query.get("vision_model") or [options["vision_model"]])[0]
        options["review_model"] = (query.get("review_model") or [options["review_model"]])[0]
        options["reasoning_effort"] = (query.get("reasoning_effort") or [options["reasoning_effort"]])[0]
        options = study_config(options)
        model = options["reason_model"]
        home = self._study_home()
        save_study_config(home, options)
        stamp = time.strftime("%Y%m%d%H%M%S")
        source = write_upload(parse_upload(self.headers.get("Content-Type") or "", body), home / "ui-reverse" / "inbox" / stamp)
        output = home / "ui-reverse" / "out" / "panel-latest"
        from hermes_swarm.study_activity import clear_study, study_is_live, touch_study

        self._reconcile_study_state()
        state = self.study_state
        if study_is_live(home, state):
            raise BotUIError("a study is already running")
        state.clear()
        state.update(
            {
                "state": "running",
                "reason_model": model,
                "vision_model": options["vision_model"],
                "review_model": options["review_model"],
                "reasoning_effort": options["reasoning_effort"],
            }
        )
        touch_study(home, phase="starting", detail=source.name)

        def job() -> None:
            try:
                result = self._run_uploaded_study(source, output, model, options)
                ledger = result.get("ledger") if isinstance(result.get("ledger"), dict) else None
                if ledger is not None:
                    save_last_ledger(home, ledger)
                summary = str(result.get("summary") or "")
                state.update(
                    {
                        "state": "ready",
                        "screens": result.get("screens", 0),
                        "skipped": result.get("skipped") or [],
                        "reason_model": result.get("reason_model") or model,
                        "vision_model": result.get("vision_model") or options["vision_model"],
                        "review_model": result.get("review_model") or options["review_model"],
                        "reasoning_effort": result.get("reasoning_effort") or options["reasoning_effort"],
                        "summary": summary,
                    }
                )
                if summary:
                    self._remember_study(summary)
            except Exception as exc:
                text = str(exc)
                key = getattr(self, "api_key", "") or ""
                if key and key in text:
                    text = "study failed"
                state.update({"state": "error", "error": text[:240]})
            finally:
                clear_study(home)

        threading.Thread(target=job, daemon=True).start()
        self._json(202, self._study_view())

    def _agent_panel_file(self) -> None:
        from hermes_swarm.agent_panel import AgentPanelError, resolve_library_download

        query = parse_qs(urlparse(self.path).query)
        agent_id = (query.get("agent") or [""])[0]
        relative = (query.get("path") or [""])[0]
        if self.directory.agents.get(agent_id) is None:
            raise BotUIError("agent not found")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("file not found")
        try:
            host = resolve_library_download(home, agent_id, relative)
        except AgentPanelError as exc:
            raise BotUIError(str(exc)) from None
        body = host.read_bytes()
        kind = "application/octet-stream"
        suffix = host.suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
            kind = f"image/{suffix.lstrip('.')}"
        elif suffix == ".md":
            kind = "text/markdown; charset=utf-8"
        elif suffix == ".txt":
            kind = "text/plain; charset=utf-8"
        self._send(
            200,
            body,
            kind,
            {"Content-Disposition": f'inline; filename="{host.name}"'},
        )

    def _agent_panel(self) -> None:
        from hermes_swarm.agent_panel import AgentPanelError, panel_view

        query = parse_qs(urlparse(self.path).query)
        agent_id = (query.get("agent") or [""])[0]
        agent = self.directory.agents.get(agent_id)
        if agent is None:
            raise BotUIError("agent not found")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("profile home is not configured")
        try:
            payload = panel_view(home, agent)
            if agent.id == "ui-reverse":
                payload["study_config"] = self._study_options()
            self._json(200, payload)
        except AgentPanelError as exc:
            raise BotUIError(str(exc)) from None

    def _agent_panel_action(self) -> None:
        from hermes_swarm.agent_panel import AgentPanelError, create_job, save_memory_note, update_job

        body = self._read_json()
        agent_id = str(body.get("agent") or "")
        if self.directory.agents.get(agent_id) is None:
            raise BotUIError("agent not found")
        home = self._study_home()
        kind = str(body.get("kind") or "")
        try:
            if kind == "cron-create":
                result = create_job(home, agent_id, str(body.get("name") or ""), str(body.get("schedule") or ""), str(body.get("prompt") or ""))
            elif kind in {"cron-save", "cron-pause", "cron-resume", "cron-run", "cron-delete"}:
                result = update_job(home, agent_id, str(body.get("id") or ""), kind.split("-", 1)[1], body)
            elif kind == "memory":
                result = {"memory": save_memory_note(home, agent_id, str(body.get("text") or ""))}
            else:
                raise AgentPanelError("invalid action")
        except AgentPanelError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, result)

    def _settings_view(self) -> None:
        from hermes_swarm.native_settings import NativeSettingsError, view

        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or ["general"])[0]
        home = getattr(self, "hermes_home", None)
        if home is None:
            self._json(200, {"agent": agent, "skills": [], "mcp": [], "toolsets": {"enabled": [], "disabled": []}, "memory_enabled": False, "cron": ""})
            return
        try:
            self._json(200, view(home, agent))
        except NativeSettingsError as exc:
            raise BotUIError(str(exc)) from None

    def _save_settings(self) -> None:
        from hermes_swarm.agent_models import AgentModelError, connected_chat_models, public_agent_models, save_agent_models
        from hermes_swarm.native_settings import (
            NativeSettingsError,
            add_mcp,
            remove_mcp,
            set_memory,
            set_skill,
            set_toolset,
            view,
        )

        body = self._read_json()
        home = self._study_home()
        agent = str(body.get("agent") or "")
        kind = str(body.get("kind") or "")
        try:
            if kind == "skill":
                saved = set_skill(home, agent, str(body.get("name") or ""), bool(body.get("enabled")))
            elif kind == "mcp-add":
                saved = add_mcp(home, agent, str(body.get("name") or ""), str(body.get("url") or ""))
            elif kind == "mcp-remove":
                saved = remove_mcp(home, agent, str(body.get("name") or ""))
            elif kind == "toolset":
                saved = set_toolset(home, agent, str(body.get("name") or ""), bool(body.get("enabled")))
            elif kind == "memory":
                saved = set_memory(home, agent, bool(body.get("enabled")))
            elif kind == "models":
                opener = getattr(self, "urlopen", urllib.request.urlopen)
                available = [item["id"] for item in connected_chat_models(home, opener=opener)]
                save_agent_models(
                    home,
                    agent,
                    principal=str(body.get("principal") or ""),
                    qa=str(body.get("qa") or ""),
                    qa_enabled=bool(body.get("qa_enabled")),
                    qa_rounds=int(body.get("qa_rounds") or 1),
                    available=available or None,
                )
                set_session_model(self.directory.sessions, f"panel:{agent}", str(body.get("principal") or ""))
                self.directory.save()
                saved = view(home, agent)
                saved["models"] = public_agent_models(home, agent, opener=opener)
            else:
                raise BotUIError("setting kind is invalid")
        except (NativeSettingsError, AgentModelError) as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, saved)

    def _hermes_home(self) -> Path:
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("profile home is not configured")
        return Path(home)

    def _hermes_skills_view(self) -> None:
        from hermes_swarm.hermes_skills import HermesSkillError, catalog, ensure_defaults

        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or [""])[0]
        home = self._hermes_home()
        try:
            ensure_defaults(home, who=self._user())
            self._json(200, catalog(home, agent))
        except HermesSkillError as exc:
            raise BotUIError(str(exc)) from None

    def _hermes_skills_preview(self) -> None:
        from hermes_swarm.hermes_skills import HermesSkillError, enabled_ids, turn_preamble

        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or ["general"])[0]
        home = self._hermes_home()
        try:
            self._json(200, {"agent": agent, "enabled": enabled_ids(home, agent), "preamble": turn_preamble(home, agent)})
        except HermesSkillError as exc:
            raise BotUIError(str(exc)) from None

    def _hermes_skills_compare(self) -> None:
        from hermes_swarm.hermes_skills import HermesSkillError, compare_skill

        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or [""])[0]
        skill = (query.get("skill") or [""])[0]
        if not agent or not skill:
            raise BotUIError("agent and skill are required")
        try:
            self._json(200, compare_skill(self._hermes_home(), agent, skill))
        except HermesSkillError as exc:
            raise BotUIError(str(exc)) from None

    def _save_hermes_skill(self) -> None:
        from hermes_swarm.hermes_skills import HermesSkillError, revert_change, set_enabled

        body = self._read_json()
        home = self._hermes_home()
        who = self._user()
        try:
            if body.get("revert"):
                saved = revert_change(home, str(body.get("revert") or ""), who)
            else:
                saved = set_enabled(home, str(body.get("agent") or ""), str(body.get("id") or ""), bool(body.get("enabled")), who)
        except HermesSkillError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, saved)

    def _study_options(self) -> dict:
        home = getattr(self, "hermes_home", None)
        if home is None:
            return study_config(None)
        try:
            return load_study_config(home)
        except OSError:
            return study_config(None)

    def _save_ui_reverse_config(self) -> None:
        saved = save_study_config(self._study_home(), self._read_json())
        self._json(200, {"config": saved})

    def _remember_study(self, summary: str) -> None:
        """Study completion updates UI Reverse state only; it does not open a chat turn."""
        _ = summary
        return

    def _run_uploaded_study(self, source: Path, output: Path, model: str, options: dict | None = None) -> dict:
        runner = getattr(self, "study_runner", None)
        if runner is not None:
            return runner(source, output, model)
        from hermes_swarm.cli import _file_secret
        from hermes_swarm.skills import SkillNotFound, load_skill
        from hermes_swarm.ui_reverse import run_study

        chosen = study_config(options)
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("study output is not configured")
        try:
            method_skill = load_skill(home, "ui-reverse", "res")
        except SkillNotFound as exc:
            raise BotUIError(str(exc)) from None
        from hermes_swarm.study_activity import touch_study

        def on_progress(phase: str, index: int, total: int) -> None:
            touch_study(home, phase=phase, detail=f"{index}/{total}")

        return run_study(
            source,
            output,
            gemini_key=_file_secret("GEMINI_API_KEY"),
            deepseek_key=_file_secret("DEEPSEEK_API_KEY"),
            reason_model=model,
            vision_model=chosen["vision_model"],
            review_model=chosen["review_model"],
            reasoning_effort=chosen["reasoning_effort"],
            method_skill=method_skill,
            on_progress=on_progress,
        )

    def _runpod_chat_turn(self, home, profile: str, model: str, message: str, progress: str, session_key: str, *, want_sse: bool = False, staged: str = "", files=None, saved_ref: str = ""):
        from hermes_swarm.run_log import add_step, begin_run, finish_run
        from hermes_swarm.runpod_chat import complete_chat, mode_for_model

        route = mode_for_model(Path(home) if home is not None else None, model)
        if route is None:
            return None
        if home is None:
            raise BotUIError("RunPod chat is not connected.")
        try:
            from hermes_swarm.runpod_gen import pod_status

            row = pod_status(Path(home), "runpod-expert", opener=getattr(self, "urlopen", urllib.request.urlopen))
            running = str(row.get("status") or "").strip().upper() == "RUNNING"
        except Exception:
            running = False
        if not running:
            raise BotUIError("RunPod is off.")
        history_rows = []
        if home is not None and profile in self.directory.agents:
            try:
                from hermes_swarm.hermes_transcript import db_for_profile, load_turns, resolve_chat_target
                api_profile, session_id = resolve_chat_target(Path(home), self.directory.agents[profile])
                for item in (load_turns(db_for_profile(Path(home), api_profile), session_id) or [])[-8:]:
                    r = str(item.get("role") or "")
                    c = str(item.get("content") or item.get("text") or "").strip()
                    if r in {"user", "assistant"} and c:
                        history_rows.append({"role": r, "content": c})
            except Exception:
                history_rows = []
        runpod_attachments: list[str] = []
        if home is not None and (staged or files):
            try:
                from hermes_swarm.attachments import load_staged

                if staged:
                    runpod_attachments = [str(item[2]) for item in load_staged(Path(home), staged) if str(item[2])]
                elif files:
                    from hermes_swarm.attachments import stage_files

                    staged_now = stage_files(Path(home), session_key or f"panel:{profile}", list(files), None)
                    runpod_attachments = [str(item.get("path") or "") for item in staged_now.get("files") or []]
            except Exception:
                runpod_attachments = []
        display_model = str(route.get("display_label") or model or "Qwen Obliterated")
        secrets = self._run_log_secrets()
        if home is not None and progress and profile in self.directory.agents and message.strip():
            # Store the user's message now so live generation notes/media are saved after it (correct chat order).
            try:
                from hermes_swarm.hermes_transcript import append_user_message, db_for_profile, resolve_chat_target

                api_profile_u, session_id_u = resolve_chat_target(Path(home), self.directory.agents[profile])
                user_row_id = append_user_message(db_for_profile(Path(home), api_profile_u), session_id_u, message, key=f"panel-user:{progress}")
                self._record_user_input_images(Path(home), profile, user_row_id, runpod_attachments)
            except Exception:
                pass
        if progress and home is not None:
            try:
                begin_run(Path(home), profile, progress, model=display_model, message=message, secrets=secrets)
                self._write_progress(progress, "thinking", model=display_model)
            except Exception:
                pass
        if want_sse:
            self._open_sse()
            self._sse_event("status", {"phase": "thinking", "label": f"{display_model}: thinking", "model": display_model, "event_at": time.time(), "run_id": progress or ""})
        try:
            reply = complete_chat(
                route["base_url"],
                route["id"],
                message,
                opener=getattr(self, "urlopen", urllib.request.urlopen),
                home=Path(home) if home is not None else None,
                agent=profile,
                history=history_rows,
                is_cancelled=(lambda: bool(progress and self._chat_is_cancelled(progress))),
                attachments=runpod_attachments or None,
                saved_ref=saved_ref or "",
                conversation=str(getattr(self, "_chat_conversation", "") or ""),
            )
        except ValueError as exc:
            err_msg = str(exc) or "RunPod chat request failed"
            if progress and home is not None:
                try:
                    add_step(Path(home), profile, progress, "model", "error", model=display_model, error=err_msg, secrets=secrets)
                    finish_run(Path(home), profile, progress, ok=False, model=display_model, error=err_msg, secrets=secrets)
                except Exception:
                    pass
            raise BotUIError(err_msg) from None
        if progress and home is not None:
            try:
                add_step(Path(home), profile, progress, "model", "ok", model=display_model, secrets=secrets)
                finish_run(Path(home), profile, progress, ok=True, model=display_model, secrets=secrets)
            except Exception:
                pass
        message_id = ""
        if home is not None and profile in self.directory.agents:
            from hermes_swarm.hermes_transcript import append_turn, db_for_profile, resolve_chat_target

            agent_obj = self.directory.agents[profile]
            api_profile, session_id = resolve_chat_target(Path(home), agent_obj)
            message_id = append_turn(
                db_for_profile(Path(home), api_profile),
                session_id,
                message,
                reply,
                home=Path(home),
                agent_id=profile,
                run_id=progress or "",
                session_source="panel",
            )
        return {"model": model, "reply": reply, "session": session_key, "run_id": progress, "message_id": message_id}

    def _runpod_mode_status(self) -> None:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        from hermes_swarm.runpod_chat import load_chat_modes

        modes = load_chat_modes(Path(home) if home is not None else None)
        payload = {
            "running": False,
            "status": "",
            "pod_id": "",
            "gpu": "",
            "uptime": "",
            "cost_per_hr": "0.24",
            "reason": modes.get("reason") or "",
            "models": {
                "obliterated": {
                    "id": modes["obliterated"]["id"],
                    "label": "Obliterated",
                    "display_label": modes["obliterated"].get("display_label") or "Qwen Obliterated",
                    "configured": bool(modes["obliterated"]["configured"]),
                },
                "advanced": {
                    "id": modes["advanced"]["id"],
                    "label": "Advanced",
                    "configured": bool(modes["advanced"]["configured"]),
                },
            },
        }
        if home is None:
            self._json(200, payload)
            return
        try:
            from hermes_swarm.runpod_gen import pod_status

            row = pod_status(Path(home), "runpod-expert", opener=getattr(self, "urlopen", urllib.request.urlopen))
            status = str(row.get("status") or "")
            payload["status"] = status
            payload["running"] = status.strip().upper() == "RUNNING"
            payload["pod_id"] = str(row.get("id") or "")
            payload["gpu"] = str(row.get("gpu") or "")
            payload["uptime"] = row.get("uptime") if row.get("uptime") not in (None, "") else ""
            if row.get("cost_per_hr") not in (None, ""):
                payload["cost_per_hr"] = str(row.get("cost_per_hr"))
        except Exception:
            payload["running"] = False
        try:
            from hermes_swarm.runpod_gen import keep_running_state

            payload["keep_running"] = bool(keep_running_state(Path(home)).get("keep_running"))
        except Exception:
            payload["keep_running"] = False
        payload["idle_minutes"] = 180
        self._json(200, payload)

    def _runpod_keep_payload(self, home) -> dict:
        from hermes_swarm.runpod_gen import keep_running_state

        state = keep_running_state(Path(home)) if home is not None else {"keep_running": False}
        locked = bool(state.get("keep_running"))
        return {
            "keep_running": locked,
            "idle_shutdown": "disabled" if locked else "enabled",
            "idle_minutes": 180,
            "updated_at": state.get("updated_at") or 0,
            "updated_by": state.get("updated_by") or "",
        }

    def _runpod_keep_running_get(self) -> None:
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        self._json(200, self._runpod_keep_payload(home))

    def _runpod_keep_running_set(self) -> None:
        body = self._read_json()
        if not isinstance(body.get("keep_running"), bool):
            raise BotUIError("keep_running must be true or false")
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("keep_running: home is not configured")
        from hermes_swarm.runpod_gen import set_keep_running

        set_keep_running(Path(home), bool(body["keep_running"]), by="panel")
        self._json(200, self._runpod_keep_payload(home))

    def _runpod_mode_start(self) -> None:
        body = self._read_json()
        if body.get("confirm") is not True:
            raise BotUIError("Confirm start. Cost is 0.24 per hour.")
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("RunPod is not connected.")
        from hermes_swarm.runpod_gen import RunPodError, start_pod

        try:
            self._json(200, start_pod(Path(home), "runpod-expert", opener=getattr(self, "urlopen", urllib.request.urlopen), confirm=True))
        except RunPodError as exc:
            # 422 (not 502): a 5xx can be swapped for a generic gateway page, and
            # app.js hides 502/503 bodies behind "Server error (HTTP 502)".
            reason = str(exc)
            print(f"[runpod/start] RunPod refused the start: {reason}", file=sys.stderr, flush=True)
            self._json(422, {"error": f"RunPod start failed: {reason}", "reason": reason})
        except Exception as exc:  # never drop the connection without a readable error
            reason = f"{type(exc).__name__}: {exc}"
            print(f"[runpod/start] unexpected error: {reason}", file=sys.stderr, flush=True)
            self._json(500, {"error": f"RunPod start failed ({type(exc).__name__}): {exc}", "reason": reason})

    def _usage_today(self) -> None:
        from hermes_swarm.context_compact import usage_periods, usage_today

        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        root = Path(home) if home is not None else None
        payload = usage_today(root)
        payload["periods"] = usage_periods(root)
        self._json(200, payload)

    def _context_agent(self, agent_id: str):
        if agent_id not in self.directory.agents or agent_id == "captain-first-mate":
            raise BotUIError("agent is required")
        home = getattr(self, "hermes_home", None) or self.directory.hermes_home
        if home is None:
            raise BotUIError("hermes home is not configured")
        return Path(home), self.directory.agents[agent_id]

    def _context_status(self) -> None:
        from hermes_swarm.context_compact import context_status

        query = parse_qs(urlparse(self.path).query)
        home, agent = self._context_agent((query.get("agent") or [""])[0])
        self._json(200, context_status(home, agent))

    def _context_compact(self) -> None:
        from hermes_swarm.context_compact import compact_agent

        body = self._read_json()
        home, agent = self._context_agent(str(body.get("agent") or ""))
        self._json(200, compact_agent(home, agent))

    def _context_settings(self) -> None:
        from hermes_swarm.context_compact import save_agent_settings

        body = self._read_json()
        home, agent = self._context_agent(str(body.get("agent") or ""))
        self._json(200, save_agent_settings(home, agent.id, body))

    def _context_search(self) -> None:
        from hermes_swarm.supermemory_client import supermemory_search

        body = self._read_json()
        home, agent = self._context_agent(str(body.get("agent") or ""))
        self._json(200, supermemory_search(home, agent.id, str(body.get("query") or "")))

    def _usage_view(self) -> None:
        from hermes_swarm.usage_store import overview, telemetry

        home = self._study_home()
        query = parse_qs(urlparse(self.path).query)
        section = (query.get("section") or ["overview"])[0]
        if section == "telemetry":
            rows = telemetry(
                home,
                agent=(query.get("agent") or [""])[0],
                provider=(query.get("provider") or [""])[0],
                kind=(query.get("kind") or [""])[0],
                since=(query.get("since") or [""])[0],
                limit=int((query.get("limit") or ["200"])[0]),
            )
            self._json(200, {"telemetry": rows})
            return
        self._json(200, overview(home))

    def _usage_export(self) -> None:
        from hermes_swarm.usage_store import export_csv

        home = self._study_home()
        query = parse_qs(urlparse(self.path).query)
        body = export_csv(
            home,
            agent=(query.get("agent") or [""])[0],
            provider=(query.get("provider") or [""])[0],
            kind=(query.get("kind") or [""])[0],
            since=(query.get("since") or [""])[0],
            limit=int((query.get("limit") or ["2000"])[0]),
        ).encode("utf-8")
        self._send(200, body, "text/csv; charset=utf-8", cache="no-store")

    def _save_usage_settings(self) -> None:
        from hermes_swarm.usage_store import save_usage_settings

        body = self._read_json()
        saved = save_usage_settings(self._study_home(), **body)
        self._json(200, {"settings": saved})

    def _save_force_provider(self) -> None:
        from hermes_swarm.model_catalog import PROVIDERS, valid_model_id
        from hermes_swarm.model_routing import load_forced_provider

        body = self._read_json()
        model = str(body.get("model") or "")
        provider = str(body.get("provider") or "")
        if not valid_model_id(model):
            raise BotUIError("unknown model")
        path = self._study_home() / "swarm-bot" / "model-force.json"
        current: dict[str, str] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = {str(k): str(v) for k, v in loaded.items()}
            except (OSError, json.JSONDecodeError):
                current = {}
        if provider and provider not in PROVIDERS:
            raise BotUIError("unknown provider")
        if provider:
            current[model] = provider
        else:
            current.pop(model, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)
        forced = load_forced_provider(self._study_home(), model)
        self._json(200, {"model": model, "provider": forced})

    def _media_generate(self) -> None:
        from hermes_swarm.media_gen import estimate_usd, generate_image

        body = self._read_json()
        prompt = str(body.get("prompt") or "").strip()
        model = str(body.get("model") or "fal-ai/fast-sdxl")
        agent = str(body.get("agent") or "general")
        if not prompt:
            raise BotUIError("prompt is required")
        home = self._study_home()
        est = estimate_usd(model)
        result = generate_image(home, prompt, model=model, opener=getattr(self, "urlopen", urllib.request.urlopen), agent=agent)
        self._json(200, {"estimate_usd": est, **result})

    def _models_view(self) -> dict:
        from hermes_swarm.model_catalog import DEFAULT_FAVORITES, PROVIDERS, catalog_view, label_for

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        if home is None:
            return {
                "providers": [
                    {"id": name, "label": spec["label"], "kind": spec["kind"], "connected": False, "status": "not connected", "models": []}
                    for name, spec in PROVIDERS.items()
                ],
                "models": [],
                "favorites": [{"id": model, "label": label_for(model)} for model in DEFAULT_FAVORITES],
            }
        opener = getattr(self, "urlopen", urllib.request.urlopen)
        from hermes_swarm.model_tiers import load_tier_map, panel_curated

        view = catalog_view(home, opener=opener)
        view.pop("owners", None)
        chat_models = [item for item in view.get("models") or [] if item.get("kind") == "chat"]
        view["chat_models"] = chat_models
        connected = {str(item.get("id") or "") for item in view.get("providers") or [] if item.get("connected")}
        tier_map = load_tier_map(home / "swarm-bot" / "model-tiers.json")
        view.update(panel_curated(chat_models, connected, tier_map))
        view["tier_map"] = tier_map
        return view

    def _remember_model_provider(self, model: str, provider: str) -> None:
        from hermes_swarm.model_catalog import provider_for, remember_owner

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        if home is None:
            return
        resolved = provider or provider_for(model)
        if resolved:
            remember_owner(home / "swarm-bot" / "model-owners.json", model, resolved)

    def _chat_provider(self, model: str) -> str:
        from hermes_swarm.model_catalog import load_owners, provider_for

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        owners = load_owners(home / "swarm-bot" / "model-owners.json") if home is not None else {}
        return provider_for(model, owners)

    def _save_model_favorites(self) -> None:
        from hermes_swarm.model_catalog import save_favorites

        body = self._read_json()
        raw = body.get("favorites")
        if not isinstance(raw, list):
            raise BotUIError("favorites are required")
        home = self._study_home()
        chosen = save_favorites(home / "swarm-bot" / "model-favorites.json", [str(item) for item in raw])
        self._json(200, {"favorites": chosen})

    def _save_provider_key(self) -> None:
        from hermes_swarm.model_catalog import save_provider_key

        body = self._read_json()
        provider = str(body.get("provider") or "")
        value = str(body.get("key") or "")
        try:
            save_provider_key(self._study_home(), provider, value)
        except CatalogError as exc:
            text = str(exc).replace(value, "") if value else str(exc)
            raise BotUIError(text.strip() or "provider key is missing") from None
        self._json(200, {"ok": True, "status": "chave guardada"})

    def _read_chat_body(self) -> tuple[str, str, str, list[tuple[str, bytes]], str, str, str]:
        from hermes_swarm.attachments import parse_chat_upload

        self._qa_this_turn = False
        self._council_pick = None
        self._chat_saved_ref = ""
        content_type = self.headers.get("Content-Type") or ""
        if "multipart/form-data" in content_type:
            length = int(self.headers.get("Content-Length") or "0")
            self._upload_too_large(length)
            fields, files = parse_chat_upload(content_type, self.rfile.read(length))
            self._qa_this_turn = str(fields.get("qa") or "").lower() in {"1", "true", "yes"}
            self._chat_conversation = str(fields.get("conversation") or "").strip()
            return (
                str(fields.get("agent") or ""),
                str(fields.get("message") or "").strip(),
                str(fields.get("session") or ""),
                files,
                "",
                str(fields.get("progress") or ""),
                str(fields.get("model") or "").strip(),
            )
        body = self._read_json()
        self._qa_this_turn = bool(body.get("qa"))
        self._council_pick = body.get("council") if isinstance(body.get("council"), dict) else None
        self._swarm_pick = body.get("swarm") if isinstance(body.get("swarm"), dict) else None
        self._want_stream = bool(body.get("stream"))
        self._chat_conversation = str(body.get("conversation") or "").strip()
        self._chat_saved_ref = str(body.get("saved_ref") or "").strip()
        return (
            str(body.get("agent") or ""),
            str(body.get("message") or "").strip(),
            str(body.get("session") or ""),
            [],
            str(body.get("staged") or ""),
            str(body.get("progress") or ""),
            str(body.get("model") or "").strip(),
        )

    def _panel_chat_model(self, session_key: str, client_model: str, profile: str) -> str:
        key = session_key or f"panel:{profile}"
        pick = (client_model or "").strip()
        if pick:
            set_session_model(self.directory.sessions, key, pick)
            self.directory.save()
            return pick
        return self.directory.active_model(key)

    def _reject_model_unavailable(
        self,
        *,
        requested: str,
        reason: str,
        suggestions: list | None = None,
    ) -> None:
        payload: dict = {
            "error": reason,
            "code": "model_unavailable",
            "requested": requested,
        }
        if suggestions:
            payload["suggestions"] = suggestions
        self._json(422, payload)

    def _record_user_input_images(self, home: Path, profile: str, user_row_id: str, attachments: list) -> None:
        """Remember the input image(s) of this turn so the user's bubble can show them."""
        if not user_row_id:
            return
        try:
            from hermes_swarm.saved_refs import record_user_inputs, ref_path

            paths = [str(p) for p in (attachments or []) if str(p)]
            labels = [Path(p).name for p in paths]
            saved_ref = str(getattr(self, "_chat_saved_ref", "") or "")
            if saved_ref and not paths:
                target = ref_path(Path(home), saved_ref)
                if target is not None:
                    paths = [str(target)]
                    row = next((r for r in __import__("hermes_swarm.saved_refs", fromlist=["list_refs"]).list_refs(Path(home)) if r["id"] == saved_ref), None)
                    labels = [f"Ref: {row['label']}" if row else "Ref"]
            if paths:
                record_user_inputs(Path(home), profile, str(user_row_id), paths[:4], labels[:4])
        except Exception:
            return

    def _refs_list(self) -> None:
        from hermes_swarm.saved_refs import list_refs

        home = getattr(self, "hermes_home", None)
        if home is None:
            self._json(200, {"refs": []})
            return
        self._json(200, {"refs": list_refs(Path(home))})

    def _refs_image(self, path: str) -> None:
        from hermes_swarm.saved_refs import ref_path

        parts = path.strip("/").split("/")
        home = getattr(self, "hermes_home", None)
        target = ref_path(Path(home), parts[2]) if home is not None and len(parts) == 4 else None
        if target is None:
            self._send(404, b"not found", "text/plain")
            return
        suffix = target.suffix.lower()
        kind = "image/jpeg" if suffix in {".jpg", ".jpeg"} else f"image/{suffix.lstrip('.') or 'png'}"
        self._send(200, target.read_bytes(), kind, {"Content-Disposition": f'inline; filename="{target.name}"', "Cache-Control": "private, max-age=300"})

    def _refs_save(self) -> None:
        """Save a reference photo: multipart file (+ label), or JSON {staged, name?, label?}."""
        from hermes_swarm.saved_refs import SavedRefError, save_ref

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("saved references are not available")
        content_type = self.headers.get("Content-Type") or ""
        length = int(self.headers.get("Content-Length") or "0")
        data = b""
        name = ""
        label = ""
        if "multipart/form-data" in content_type:
            from hermes_swarm.attachments import parse_chat_upload

            self._upload_too_large(length)
            fields, files = parse_chat_upload(content_type, self.rfile.read(length))
            if not files:
                raise BotUIError("no image was sent")
            name, data = files[0]
            label = str(fields.get("label") or "")
        else:
            body = self._read_json()
            label = str(body.get("label") or "")
            token = str(body.get("staged") or "").strip()
            wanted = Path(str(body.get("name") or "")).name
            media = str(body.get("media") or "").strip()
            if token:
                from hermes_swarm.attachments import load_staged

                prepared = load_staged(Path(home), token)
                match = next((item for item in prepared if not wanted or Path(item[0]).name == wanted), None)
                if match is None:
                    raise BotUIError("attachment not found")
                name, data = str(match[0]), bytes(match[1])
            elif media:
                from hermes_swarm.media_library import MediaError, resolve_media

                try:
                    source = resolve_media(Path(home), media)
                except MediaError:
                    raise BotUIError("image not found") from None
                name, data = source.name, source.read_bytes()
            elif str(body.get("library_path") or "").strip():
                from hermes_swarm.agent_panel import AgentPanelError, resolve_library_download

                try:
                    source = Path(resolve_library_download(Path(home), str(body.get("agent") or "runpod-expert"), str(body.get("library_path") or "")))
                except (AgentPanelError, OSError, ValueError):
                    raise BotUIError("image not found") from None
                if not source.is_file():
                    raise BotUIError("image not found")
                name, data = source.name, source.read_bytes()
            else:
                raise BotUIError("send an image file, a staged attachment id, or a media path")
        try:
            saved = save_ref(Path(home), data, name=name, label=label)
        except SavedRefError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, {"ok": True, "ref": saved})

    def _refs_delete(self, ref_id: str) -> None:
        from hermes_swarm.saved_refs import delete_ref

        home = getattr(self, "hermes_home", None)
        if home is None or not delete_ref(Path(home), str(ref_id or "")):
            self._json(404, {"error": "saved reference not found"})
            return
        self._json(200, {"ok": True, "deleted": ref_id})

    def _stage_upload(self) -> None:
        import time as time_mod

        from hermes_swarm.attachments import AttachmentError, parse_chat_upload, stage_files
        from hermes_swarm.bot_host import profile_owner
        from hermes_swarm.run_log import add_step, begin_run

        query = parse_qs(urlparse(self.path).query)
        run_id = (query.get("run") or [""])[0]
        agent_id = (query.get("agent") or [""])[0] or "general"
        content_type = self.headers.get("Content-Type") or ""
        length = int(self.headers.get("Content-Length") or "0")
        self._upload_too_large(length)
        started = time_mod.time()
        _fields, files = parse_chat_upload(content_type, self.rfile.read(length))
        if not files:
            raise BotUIError("Attachments were not saved")
        home = self._study_home()
        session = str(_fields.get("session") or "panel")
        secrets = self._run_log_secrets()
        if agent_id in self.directory.agents and run_id:
            begin_run(home, agent_id, run_id, message="upload", secrets=secrets)
            self._active_run = (agent_id, run_id)
        try:
            saved = stage_files(home, session, files, profile_owner(home))
        except AttachmentError as exc:
            if run_id and agent_id in self.directory.agents:
                add_step(
                    home,
                    agent_id,
                    run_id,
                    "upload",
                    "error",
                    error=str(exc),
                    ms=(time_mod.time() - started) * 1000,
                    secrets=secrets,
                )
            raise BotUIError(str(exc)) from None
        names = ", ".join(Path(name).name for name, _payload in files[:4])
        extra = len(files) - min(4, len(files))
        detail = f"{len(files)} file(s), {round(length / (1024 * 1024), 1)} MB — {names}"
        if extra > 0:
            detail += f" (+{extra} more)"
        if run_id and agent_id in self.directory.agents:
            zips = sum(1 for name, _payload in files if Path(name).suffix.lower() == ".zip")
            add_step(
                home,
                agent_id,
                run_id,
                "upload",
                "ok",
                detail=detail,
                ms=(time_mod.time() - started) * 1000,
                secrets=secrets,
            )
            if zips:
                add_step(
                    home,
                    agent_id,
                    run_id,
                    "unzip",
                    "ok",
                    detail=f"{saved.get('files', []) and len(saved.get('files', []))} stored paths",
                    secrets=secrets,
                )
        self._json(200, saved)

    def _health_status(self) -> None:
        from hermes_swarm.health_status import public_view

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        self._json(200, public_view(Path(home) if home is not None else None))

    def _chat_progress(self) -> None:
        token = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
        if not re.fullmatch(r"[a-f0-9]{16,32}", token or ""):
            self._json(200, {"phase": ""})
            return
        home = getattr(self, "hermes_home", None)
        path = home / "swarm-bot" / "progress" / f"{token}.json" if home is not None else None
        if path is None or not path.is_file():
            self._json(200, {"phase": ""})
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"phase": ""}
        if not isinstance(payload, dict):
            payload = {"phase": ""}
        self._json(
            200,
            {
                key: payload.get(key)
                for key in (
                    "phase",
                    "elapsed",
                    "model",
                    "images",
                    "read",
                    "files",
                    "native_vision",
                    "partial",
                    "detail",
                    "tool",
                    "label",
                    "started",
                    "event_at",
                    "approval",
                    "pending_steer",
                )
            },
        )

    def _runs_state(self) -> dict:
        server = getattr(self, "server", None)
        if server is None:
            state = getattr(self, "_runs_state_local", None)
            if state is None:
                state = {}
                self._runs_state_local = state
            return state
        state = getattr(server, "herdz_runs", None)
        if state is None:
            state = {}
            server.herdz_runs = state
        return state

    def _runs_lock(self):
        state = self._runs_state()
        lock = state.get("lock")
        if lock is None or not hasattr(lock, "acquire"):
            lock = threading.Lock()
            state["lock"] = lock
        return lock

    def _chat_cancel_flags(self) -> dict[str, bool]:
        state = self._runs_state()
        flags = state.get("cancelled")
        if not isinstance(flags, dict):
            flags = {}
            state["cancelled"] = flags
        return flags

    def _claim_agent_run(self, agent: str, progress: str) -> str:
        """Reserve this agent. Return the progress token already running, or ''."""
        if not agent or not progress:
            return ""
        with self._runs_lock():
            state = self._runs_state()
            by_agent = state.setdefault("by_agent", {})
            by_progress = state.setdefault("by_progress", {})
            existing = str(by_agent.get(agent) or "")
            if existing and existing != progress:
                return existing
            by_agent[agent] = progress
            slot = by_progress.get(progress)
            if not isinstance(slot, dict):
                from hermes_swarm.hermes_transcript import api_profile

                slot = {"agent": agent, "profile": api_profile(agent), "run_id": "", "pending_steer": []}
                by_progress[progress] = slot
            return ""

    def _bind_gateway_run(self, progress: str, agent: str, run_id: str) -> None:
        if not progress or not run_id or any(char in run_id for char in "\r\n/ "):
            return
        from hermes_swarm.hermes_transcript import api_profile

        with self._runs_lock():
            state = self._runs_state()
            by_progress = state.setdefault("by_progress", {})
            slot = by_progress.get(progress)
            if not isinstance(slot, dict):
                slot = {"agent": agent, "profile": api_profile(agent), "run_id": "", "pending_steer": []}
                by_progress[progress] = slot
            slot["run_id"] = run_id
            slot["agent"] = agent or slot.get("agent") or ""
            slot["profile"] = api_profile(str(slot.get("agent") or agent))

    def _release_agent_run(self, agent: str, progress: str) -> None:
        with self._runs_lock():
            state = self._runs_state()
            by_agent = state.get("by_agent") or {}
            if by_agent.get(agent) == progress:
                by_agent.pop(agent, None)
            (state.get("by_progress") or {}).pop(progress, None)

    def _run_slot(self, progress: str) -> dict:
        with self._runs_lock():
            slot = (self._runs_state().get("by_progress") or {}).get(progress)
            return dict(slot) if isinstance(slot, dict) else {}

    def _note_pending_steer(self, progress: str, pending: list[str]) -> None:
        with self._runs_lock():
            slot = (self._runs_state().get("by_progress") or {}).get(progress)
            if isinstance(slot, dict):
                slot["pending_steer"] = list(pending)
        self._write_progress(progress, "thinking", pending_steer=list(pending))

    def _chat_is_cancelled(self, token: str) -> bool:
        if not token:
            return False
        return bool(self._chat_cancel_flags().get(token))

    def _chat_raise_if_cancelled(self, token: str) -> None:
        if self._chat_is_cancelled(token):
            raise BotUIError("Run stopped by operator")

    def _chat_steer(self) -> None:
        from hermes_swarm.hermes_skills import is_captain
        from hermes_swarm.gateway_runs import steer_run

        body = self._read_json()
        agent = str(body.get("agent") or "").strip()
        progress = str(body.get("progress") or body.get("id") or "").strip()
        text = str(body.get("text") or body.get("input") or body.get("message") or "").strip()
        if is_captain(agent) or agent not in self.directory.agents:
            raise BotUIError("agent is not available")
        if not re.fullmatch(r"[a-f0-9]{16,32}", progress) or not text:
            self._json(200, {"accepted": False, "reason": "finished"})
            return
        slot = self._run_slot(progress)
        run_id = str(slot.get("run_id") or "")
        if not run_id or str(slot.get("agent") or "") != agent:
            self._json(200, {"accepted": False, "reason": "finished"})
            return
        accepted = steer_run(
            self.api_base,
            self.api_key,
            str(slot.get("profile") or "default"),
            run_id,
            text,
            getattr(self, "urlopen", urllib.request.urlopen),
        )
        if accepted:
            self._json(200, {"accepted": True})
            return
        self._json(200, {"accepted": False, "reason": "finished"})

    def _chat_cancel(self) -> None:
        body = self._read_json()
        token = str(body.get("id") or body.get("progress") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{16,32}", token):
            raise BotUIError("run id is invalid")
        self._chat_cancel_flags()[token] = True
        self._write_progress(token, "cancelled")
        slot = self._run_slot(token)
        run_id = str(slot.get("run_id") or "")
        if run_id:
            from hermes_swarm.gateway_runs import stop_run

            stop_run(
                self.api_base,
                self.api_key,
                str(slot.get("profile") or "default"),
                run_id,
                getattr(self, "urlopen", urllib.request.urlopen),
            )
        home = getattr(self, "hermes_home", None)
        if home is not None:
            from hermes_swarm.run_log import add_step

            profile = str(body.get("agent") or "")
            if profile in self.directory.agents:
                add_step(home, profile, token, "cancel", "ok", detail="stopped by operator", secrets=self._run_log_secrets())
            if profile in self.directory.agents:
                # Tell every open panel (live stream / polling / reload) that this run is over,
                # and drop late progress from the cancelled generation so the card cannot come back.
                try:
                    from hermes_swarm.media_library import publish_stopped

                    publish_stopped(Path(home), profile)
                except Exception:
                    pass
        self._json(200, {"ok": True, "id": token})

    def _link_store_get(self) -> None:
        from hermes_swarm.link_store import public_store

        home = getattr(self, "hermes_home", None)
        self._json(200, public_store(Path(home)) if home is not None else {"apis": [], "ssh": []})

    def _link_store_post(self) -> None:
        from hermes_swarm.link_store import LinkError, delete_link, public_store, save_api, save_ssh, set_grant

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("connections are not available")
        body = self._read_json()
        action = str(body.get("action") or "save")
        try:
            if action == "delete":
                delete_link(Path(home), str(body.get("kind") or ""), str(body.get("id") or ""))
            elif action == "grant":
                set_grant(Path(home), str(body.get("kind") or ""), str(body.get("id") or ""), str(body.get("agent") or ""), bool(body.get("enabled")))
            elif str(body.get("kind") or "") == "ssh":
                if not body.get("label") and body.get("name"):
                    body = dict(body)
                    body["label"] = body.get("name")
                save_ssh(Path(home), body)
            else:
                save_api(
                    Path(home),
                    ident=str(body.get("id") or ""),
                    name=str(body.get("name") or ""),
                    key=str(body.get("key") or ""),
                    grant_agent=str(body.get("grant_agent") or body.get("agent") or ""),
                )
        except LinkError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, public_store(Path(home)))

    def _loras_get(self) -> None:
        from hermes_swarm.lora_registry import load_loras

        home = getattr(self, "hermes_home", None)
        self._json(200, {"loras": load_loras(Path(home)) if home is not None else []})

    def _loras_post(self) -> None:
        from hermes_swarm.lora_registry import LoraError, load_loras, sync_lora, upsert_lora

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("LoRAs are not available")
        body = self._read_json()
        try:
            row = upsert_lora(Path(home), body)
            if body.get("sync"):
                row = sync_lora(Path(home), row, str(body.get("agent") or "runpod-expert"), pod_running=bool(body.get("pod_running")))
        except LoraError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, {"loras": load_loras(Path(home)), "lora": row})

    def _loras_identity(self, lora_id: str) -> None:
        from hermes_swarm.lora_registry import LoraError, load_loras, update_lora_identity

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("LoRAs are not available")
        body = self._read_json()
        prompt = body.get("identity_prompt") if "identity_prompt" in body else None
        inject = body.get("inject_identity") if "inject_identity" in body else None
        if prompt is not None and not isinstance(prompt, str):
            raise BotUIError("identity_prompt must be text")
        try:
            row = update_lora_identity(Path(home), lora_id, identity_prompt=prompt, inject_identity=inject)
        except LoraError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, {"loras": load_loras(Path(home)), "lora": row})

    def _loras_upload(self) -> None:
        from hermes_swarm.lora_registry import LoraError, load_loras, save_upload, upsert_lora

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("LoRAs are not available")
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 2_000_000_000:
            raise BotUIError("upload is empty or too large")
        filename = str(self.headers.get("X-Filename") or "lora.safetensors")
        temporary = Path(home) / "loras" / ".upload"
        temporary.parent.mkdir(parents=True, exist_ok=True)
        remaining = length
        with temporary.open("wb") as handle:
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                handle.write(chunk)
                remaining -= len(chunk)
        try:
            with temporary.open("rb") as handle:
                save_upload(Path(home), filename, handle)
            upsert_lora(Path(home), {"id": Path(filename).stem, "name": Path(filename).stem, "filename": Path(filename).name})
        except LoraError as exc:
            raise BotUIError(str(exc)) from None
        finally:
            temporary.unlink(missing_ok=True)
        self._json(200, {"loras": load_loras(Path(home))})

    def _media_file(self) -> None:
        from hermes_swarm.media_library import MediaError, resolve_media

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("image not found")
        query = parse_qs(urlparse(self.path).query)
        name = (query.get("name") or [""])[0]
        download = (query.get("download") or [""])[0] == "1"
        try:
            path = resolve_media(Path(home), name)
        except MediaError as exc:
            raise BotUIError(str(exc)) from None
        kind = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
        if path.suffix.lower() == ".webp":
            kind = "image/webp"
        elif path.suffix.lower() == ".gif":
            kind = "image/gif"
        elif path.suffix.lower() == ".mp4":
            kind = "video/mp4"
        elif path.suffix.lower() == ".webm":
            kind = "video/webm"
        disposition = "attachment" if download else "inline"
        self._send(200, path.read_bytes(), kind, extra={"Content-Disposition": f'{disposition}; filename="{path.name}"'})

    def _media_zip(self) -> None:
        from hermes_swarm.media_library import MediaError, zip_images

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("no images to download")
        query = parse_qs(urlparse(self.path).query)
        raw_files = (query.get("files") or [""])[0]
        names = [part for part in raw_files.split(",") if part.strip()] if raw_files else None
        try:
            payload, filename = zip_images(
                Path(home),
                agent=(query.get("agent") or [""])[0],
                day=(query.get("date") or [""])[0],
                batch=(query.get("batch") or [""])[0],
                files=names,
            )
        except MediaError as exc:
            raise BotUIError(str(exc)) from None
        self._send(
            200,
            payload,
            "application/zip",
            extra={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _media_live(self) -> None:
        from hermes_swarm.media_library import read_live

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("agent is required")
        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,48}", agent):
            raise BotUIError("agent is required")
        since_raw = (query.get("since") or [""])[0]
        backlog = bool(since_raw)
        since = int(since_raw) if since_raw.isdigit() else 0
        if (query.get("poll") or [""])[0] == "1":
            cursor, events = read_live(Path(home), agent, since, backlog=backlog)
            self._json(200, {"since": cursor, "events": events})
            return
        cursor, events = read_live(Path(home), agent, since, backlog=backlog)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for event in events:
                name = str(event.get("kind") or "progress")
                if name not in {"image", "progress", "batch"}:
                    name = "progress"
                body = json.dumps(event, ensure_ascii=False)
                self.wfile.write(f"event: {name}\ndata: {body}\n\n".encode())
                cursor = max(cursor, int(event.get("seq") or 0))
            self.wfile.flush()
            events = []
            time.sleep(0.4)
            cursor, events = read_live(Path(home), agent, cursor, backlog=True)
        self.wfile.write(f"event: ping\ndata: {json.dumps({'since': cursor})}\n\n".encode())
        self.wfile.flush()
        self.close_connection = True

    def _media_batch(self) -> None:
        from hermes_swarm.media_library import MediaError, read_batch

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("batch not found")
        query = parse_qs(urlparse(self.path).query)
        try:
            payload = read_batch(Path(home), (query.get("id") or [""])[0])
        except MediaError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, payload)

    def _civitai_file(self) -> None:
        from hermes_swarm.civitai_gen import CivitaiError, resolve_image

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("image not found")
        query = parse_qs(urlparse(self.path).query)
        name = (query.get("name") or [""])[0]
        try:
            path = resolve_image(Path(home), name)
        except CivitaiError as exc:
            raise BotUIError(str(exc)) from None
        kind = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
        self._send(200, path.read_bytes(), kind, extra={"Content-Disposition": f'inline; filename="{path.name}"'})

    def _artifact_file(self) -> None:
        from hermes_swarm.artifacts import ArtifactError, content_type, resolve_artifact

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("artifacts are not available")
        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or [""])[0]
        run_id = (query.get("run") or [""])[0]
        name = (query.get("name") or [""])[0]
        try:
            path = resolve_artifact(Path(home), agent, run_id, name)
        except ArtifactError as exc:
            raise BotUIError(str(exc)) from None
        data = path.read_bytes()
        kind = content_type(name)
        disposition = "inline" if kind.startswith("image/") or kind == "application/pdf" else "attachment"
        self._send(
            200,
            data,
            kind,
            extra={"Content-Disposition": f'{disposition}; filename="{name}"', "X-Content-Type-Options": "nosniff"},
        )

    def _attachments_browse(self) -> None:
        from hermes_swarm.attachments import AttachmentError, load_staged

        query = parse_qs(urlparse(self.path).query)
        token = (query.get("id") or [""])[0].strip()
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("attachments are not available")
        try:
            prepared = load_staged(home, token)
        except AttachmentError as exc:
            raise BotUIError(str(exc)) from None
        files = []
        for name, _data, host, container in prepared:
            files.append(
                {
                    "name": Path(name).name,
                    "host": host,
                    "container": container,
                    "url": f"/api/attachments/file?id={token}&name={quote(Path(name).name)}",
                }
            )
        self._json(200, {"id": token, "count": len(files), "files": files})

    def _attachments_archive(self) -> None:
        import io
        import zipfile

        from hermes_swarm.attachments import AttachmentError, load_staged

        query = parse_qs(urlparse(self.path).query)
        token = (query.get("id") or [""])[0].strip()
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("attachments are not available")
        try:
            prepared = load_staged(home, token)
        except AttachmentError as exc:
            raise BotUIError(str(exc)) from None
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for name, data, host, _container in prepared:
                label = Path(name).name
                payload = data if data else Path(host).read_bytes()
                archive.writestr(label, payload)
        payload = buffer.getvalue()
        filename = f"hermes-attachments-{token[:8]}.zip"
        self._send(
            200,
            payload,
            "application/zip",
            {"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _attachments_file(self) -> None:
        from hermes_swarm.attachments import AttachmentError, load_staged

        query = parse_qs(urlparse(self.path).query)
        token = (query.get("id") or [""])[0].strip()
        wanted = (query.get("name") or [""])[0].strip()
        if not wanted:
            raise BotUIError("file name is required")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("attachments are not available")
        try:
            prepared = load_staged(home, token)
        except AttachmentError as exc:
            raise BotUIError(str(exc)) from None
        match = next((item for item in prepared if Path(item[0]).name == wanted), None)
        if match is None:
            self._send(404, b"not found", "text/plain")
            return
        host = Path(match[2])
        if not host.is_file():
            self._send(404, b"not found", "text/plain")
            return
        body = host.read_bytes()
        kind = "application/octet-stream"
        suffix = host.suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            kind = f"image/{suffix.lstrip('.')}"
        elif suffix == ".md":
            kind = "text/markdown; charset=utf-8"
        elif suffix == ".txt":
            kind = "text/plain; charset=utf-8"
        self._send(
            200,
            body,
            kind,
            {"Content-Disposition": f'inline; filename="{Path(wanted).name}"'},
        )

    def _write_progress(self, token: str, phase: str, **fields) -> None:
        if not re.fullmatch(r"[a-f0-9]{16,32}", token or ""):
            return
        home = getattr(self, "hermes_home", None)
        if home is None:
            return
        clocks = getattr(self, "_progress_clock", None)
        if clocks is None:
            clocks = {}
            self._progress_clock = clocks
        clocks.setdefault(token, time.time())
        path = home / "swarm-bot" / "progress" / f"{token}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        previous: dict = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = {}
            if isinstance(loaded, dict):
                previous = loaded

        def kept(name: str, default):
            if name in fields:
                return fields[name]
            if name in previous:
                return previous[name]
            return default

        payload = {
            "phase": phase,
            "elapsed": round(time.time() - clocks[token], 1),
            "model": str(kept("model", "") or ""),
            "images": int(kept("images", 0) or 0),
            "read": int(kept("read", 0) or 0),
            "files": int(kept("files", 0) or 0),
            "native_vision": bool(kept("native_vision", False)),
            "partial": str(kept("partial", "") or "")[:100000],
            "detail": str(kept("detail", "") or "")[:200],
            "tool": str(kept("tool", "") or "")[:80],
            "label": str(kept("label", "") or "")[:200],
            "started": kept("started", 0) or 0,
            "event_at": kept("event_at", 0) or 0,
            "approval": kept("approval", None) if phase == "approval" else None,
            "pending_steer": list(kept("pending_steer", []) or []),
        }
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, path)

    def _with_files(
        self,
        message: str,
        files: list[tuple[str, bytes]],
        provider: str,
        model: str,
        session: str,
        prepared=None,
        on_progress=None,
        cancel_token: str = "",
    ) -> tuple[str, list, dict]:
        from hermes_swarm.attachments import IMAGE_MODEL, AttachmentError, describe_image, model_sees_images, prepare_context
        from hermes_swarm.bot_host import profile_owner

        has_files = bool(files or prepared)
        sees = has_files and model_sees_images(provider, model) and provider not in {"", "deepseek"}
        home = getattr(self, "hermes_home", None)

        def describe(name: str, data: bytes, vision_model: str = IMAGE_MODEL) -> str:
            import time as time_mod

            from hermes_swarm.run_log import add_step

            if cancel_token and self._chat_is_cancelled(cancel_token):
                raise AttachmentError("Run stopped by operator")
            custom = getattr(self, "describe_image", None)
            started = time_mod.time()
            ctx = getattr(self, "_run_log_ctx", None)
            try:
                if custom is not None:
                    text = custom(name, data)
                else:
                    from hermes_swarm.cli import _file_secret

                    text = describe_image(
                        name,
                        data,
                        _file_secret("GEMINI_API_KEY"),
                        getattr(self, "urlopen", urllib.request.urlopen),
                        vision_model,
                    )
            except Exception as exc:
                if ctx:
                    home, agent_id, run_id, secrets = ctx
                    add_step(
                        home,
                        agent_id,
                        run_id,
                        "vision",
                        "error",
                        model=vision_model,
                        detail=Path(name).name,
                        error=str(exc),
                        ms=(time_mod.time() - started) * 1000,
                        secrets=secrets,
                    )
                raise
            if ctx:
                home, agent_id, run_id, secrets = ctx
                add_step(
                    home,
                    agent_id,
                    run_id,
                    "vision",
                    "ok",
                    model=vision_model,
                    detail=Path(name).name,
                    ms=(time_mod.time() - started) * 1000,
                    secrets=secrets,
                )
                try:
                    from hermes_swarm.usage_hooks import log_inference

                    est_in = max(500, len(text) // 4)
                    log_inference(
                        home,
                        agent=agent_id,
                        kind="vision",
                        requested_provider="gemini",
                        served_provider="gemini",
                        requested_model=vision_model,
                        served_model=vision_model,
                        prompt_tokens=est_in,
                        completion_tokens=max(80, len(text) // 4),
                        duration_ms=(time_mod.time() - started) * 1000,
                        run_id=run_id or "",
                        cost_estimated=True,
                    )
                except Exception:
                    pass
            return text

        return prepare_context(
            message,
            files,
            sees=sees,
            describe=describe,
            home=home,
            session=session,
            owner=profile_owner(home) if home is not None else None,
            prepared=prepared,
            on_progress=on_progress,
            native_vision_model=model if sees else "",
        )

    def _council_view(self) -> None:
        from hermes_swarm.council import load_council

        query = parse_qs(urlparse(self.path).query)
        council_id = (query.get("id") or [""])[0]
        home = getattr(self, "hermes_home", None)
        record = load_council(home, council_id) if home is not None else None
        if record is None:
            raise BotUIError("council not found")
        self._json(200, {"council": record})

    def _council_models(self) -> None:
        from hermes_swarm.council import load_presets, models_for
        from hermes_swarm.roster import allowlist, limits, load_last

        home = getattr(self, "hermes_home", None)
        models = models_for(home) if home is not None else []
        self._json(
            200,
            {
                "models": models,
                "agents": [{"id": name, "label": name} for name in (allowlist(home) if home is not None else ())],
                "limits": limits(home),
                "last": {"council": load_last(home, "council") if home is not None else {}, "swarm": load_last(home, "swarm") if home is not None else {}},
                "presets": load_presets(home) if home is not None else [],
            },
        )

    def _council_presets(self) -> None:
        from hermes_swarm.council import load_presets

        home = getattr(self, "hermes_home", None)
        self._json(200, {"presets": load_presets(home) if home is not None else []})

    def _save_council_preset(self) -> None:
        from hermes_swarm.council import CouncilError, save_preset

        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("profile home is not configured")
        body = self._read_json()
        try:
            rows = save_preset(
                home,
                str(body.get("name") or ""),
                body.get("members") if isinstance(body.get("members"), list) else [],
                body.get("judge") if isinstance(body.get("judge"), dict) else {},
            )
        except CouncilError as exc:
            raise BotUIError(str(exc)) from None
        self._json(200, {"presets": rows})

    def _council_turn(self, profile: str, message: str, progress: str, home) -> dict | None:
        import threading

        from hermes_swarm.council import marker, panel_complete, save_council
        from hermes_swarm.roster import SelectionError, limits, picks_from, run_profile, run_queued

        pick = getattr(self, "_council_pick", None) or {}
        try:
            prompt, members = picks_from(message, "council", pick, home, "council")
        except SelectionError as exc:
            raise BotUIError(str(exc)) from None
        if prompt is None:
            return None
        if home is None:
            raise BotUIError("profile home is not configured")
        if not members:
            members = [{"kind": "agent", "id": profile if profile != "captain-first-mate" else "general", "label": profile}]
        rows = []
        for index, item in enumerate(members, start=1):
            kind = item.get("kind") or "model"
            rows.append(
                {
                    "id": item.get("id") or f"m{index}",
                    "kind": kind,
                    "provider": item.get("provider") or "",
                    "label": item.get("label") or item.get("id"),
                    "status": "queued",
                    "output": "",
                    "error": "",
                    "log": "Queued.",
                    "tokens": None,
                    "cost": "",
                }
            )
        judge = pick.get("judge") if isinstance(pick.get("judge"), dict) else {}
        record = {
            "id": "c" + __import__("secrets").token_hex(5),
            "agent": profile,
            "prompt": prompt,
            "status": "queued",
            "members": rows,
            "judge": {"id": judge.get("id") or "", "provider": judge.get("provider") or "", "label": judge.get("label") or judge.get("id") or "Judge", "kind": judge.get("kind") or "model", "status": "queued", "output": "", "agreements": [], "disagreements": [], "tokens": None, "cost": "", "error": ""},
        }
        save_council(home, record)
        caps = limits(home)

        def work() -> None:
            def on_update() -> None:
                save_council(home, record)

            def model_call(row: dict) -> dict:
                return panel_complete(home, str(row.get("provider") or ""), str(row.get("id") or ""), [{"role": "user", "content": prompt}])

            def agent_call(row: dict) -> dict:
                return run_profile(str(row.get("id") or ""), prompt)

            run_queued(rows, model_call=model_call, agent_call=agent_call, parallel=caps["parallel"], kanban_processes=caps["kanban_processes"], on_update=on_update)
            if os.environ.get("HERDZ_PROFILE_RUNNER") == "skip":
                record["status"] = "done"
                record["judge"]["status"] = "done"
                save_council(home, record)
                return
            lines = [f"{row.get('label')}: {row.get('output') or row.get('error') or ''}" for row in rows]
            judged = panel_complete(
                home,
                str(judge.get("provider") or "deepseek"),
                str(judge.get("id") or "deepseek-flash"),
                [{"role": "user", "content": "Reply with JSON only: {\"agreements\":[],\"disagreements\":[],\"answer\":\"\"}\n\n" + "\n".join(lines)}],
            )
            import json as _json

            try:
                parsed = _json.loads(str(judged.get("text") or "").strip())
            except _json.JSONDecodeError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            record["judge"]["agreements"] = parsed.get("agreements") if isinstance(parsed.get("agreements"), list) else []
            record["judge"]["disagreements"] = parsed.get("disagreements") if isinstance(parsed.get("disagreements"), list) else []
            record["judge"]["output"] = str(parsed.get("answer") or judged.get("text") or "")
            record["judge"]["status"] = "done" if record["judge"]["output"] else "error"
            record["judge"]["cost"] = str(judged.get("cost") or "")
            record["status"] = record["judge"]["status"]
            save_council(home, record)

        threading.Thread(target=work, daemon=True).start()
        reply = f"Council started. {len(rows)} members, then a judge. Extra rows wait their turn.\n\n{marker(record['id'])}"
        from hermes_swarm.hermes_transcript import append_turn, bind_thread, db_for_profile, resolve_chat_target

        agent = self.directory.agents[profile]
        api_profile, session_id = resolve_chat_target(home, agent)
        db = db_for_profile(home, api_profile)
        bind_thread(db, session_id, agent.id, self.directory.chat_id, agent.topic_id)
        append_turn(db, session_id, message.strip(), reply, home=home, agent_id=agent.id, run_id=progress or "", session_source="panel")
        return {"model": str(judge.get("id") or ""), "reply": reply, "run_id": progress or "", "council_id": record["id"]}

    def _swarms_view(self) -> None:
        from hermes_swarm.swarm import list_swarms, public_swarm

        query = parse_qs(urlparse(self.path).query)
        agent = (query.get("agent") or [""])[0]
        home = getattr(self, "hermes_home", None)
        rows = [] if home is None else [public_swarm(item) for item in list_swarms(home, agent)]
        self._json(200, {"swarms": rows})

    def _swarm_view(self) -> None:
        from hermes_swarm.swarm import load_swarm, public_swarm

        query = parse_qs(urlparse(self.path).query)
        swarm_id = (query.get("id") or [""])[0]
        home = getattr(self, "hermes_home", None)
        record = load_swarm(home, swarm_id) if home is not None else None
        if record is None:
            raise BotUIError("swarm not found")
        self._json(200, {"swarm": public_swarm(record)})

    def _swarm_handoff(self, message: str, home) -> str | None:
        """Plain ``/swarm`` becomes a normal turn so the agent calls delegate_task."""
        from hermes_swarm.roster import SelectionError, load_last, parse_command
        from hermes_swarm.swarm import swarm_turn_text

        try:
            parsed = parse_command(message, "swarm")
        except SelectionError as exc:
            raise BotUIError(str(exc)) from None
        if parsed is None or parsed.get("picks"):
            return None
        posted = getattr(self, "_swarm_pick", None) or {}
        if isinstance(posted, dict) and (posted.get("workers") or posted.get("verifier")):
            return None
        remembered = load_last(home, "swarm") if home is not None else {}
        if isinstance(remembered, dict) and remembered.get("picks"):
            return None
        return swarm_turn_text(str(parsed["prompt"]))

    def _swarm_turn(self, profile: str, message: str, progress: str, home) -> dict | None:
        """Start a swarm from ``/swarm``. Returns None for an ordinary chat."""
        import threading

        from hermes_swarm.council import panel_complete
        from hermes_swarm.roster import SelectionError, limits, picks_from, run_profile, run_queued
        from hermes_swarm.swarm import WORKER_MODEL, finish_workers, marker, new_swarm, plan_from_decomposition, save_swarm

        body = getattr(self, "_swarm_pick", None) or {}
        swarm_body = {"workers": body.get("workers"), "verifier": body.get("verifier")} if isinstance(body, dict) else {}
        try:
            goal, picks = picks_from(message, "swarm", swarm_body, home, "swarm")
        except SelectionError as exc:
            raise BotUIError(str(exc)) from None
        if goal is None:
            return None
        if home is None:
            raise BotUIError("profile home is not configured")
        if not picks:
            picks = [{"kind": "agent", "id": profile if profile != "captain-first-mate" else "general", "label": profile}]
        plan = plan_from_decomposition(goal, profile, {"workers": []})
        workers = []
        for index, item in enumerate(picks, start=1):
            kind = item.get("kind") or "model"
            workers.append(
                {
                    "id": f"w{index}",
                    "kind": kind,
                    "title": item.get("label") or item.get("id"),
                    "profile": item.get("id") if kind == "agent" else "",
                    "goal": goal,
                    "context": "Use this profile's tools and SOUL." if kind == "agent" else "Answer with no tools.",
                    "model": item.get("id"),
                    "provider": item.get("provider") or "",
                    "tools": kind == "agent",
                    "status": "queued",
                    "log": "Queued.",
                    "output": "",
                    "tokens": None,
                    "cost": "",
                }
            )
        plan["workers"] = workers
        verifier = body.get("verifier") if isinstance(body.get("verifier"), dict) else {}
        if verifier.get("id"):
            plan["verifier"]["model"] = verifier.get("id")
            plan["verifier"]["provider"] = verifier.get("provider") or ""
            plan["verifier"]["kind"] = verifier.get("kind") or "model"
            plan["verifier"]["title"] = verifier.get("label") or verifier.get("id")
        plan["verifier"]["status"] = "queued"
        plan["verifier"]["log"] = "Queued until the workers finish."
        record = new_swarm(profile, goal, plan)
        save_swarm(home, record)
        caps = limits(home)

        def work() -> None:
            def on_update() -> None:
                save_swarm(home, record)

            def model_call(row: dict) -> dict:
                return panel_complete(home, str(row.get("provider") or ""), str(row.get("model") or ""), [{"role": "user", "content": goal}])

            def agent_call(row: dict) -> dict:
                return run_profile(str(row.get("profile") or row.get("title") or ""), goal)

            try:
                run_queued(workers, model_call=model_call, agent_call=agent_call, parallel=caps["parallel"], kanban_processes=caps["kanban_processes"], on_update=on_update)
                if os.environ.get("HERDZ_PROFILE_RUNNER") != "skip":
                    notes = "\n".join(f"- {row.get('title')}: {row.get('output') or row.get('error') or ''}" for row in workers)
                    if plan["verifier"].get("kind") == "agent":
                        checked = run_profile(str(plan["verifier"].get("profile") or plan["verifier"].get("title") or profile), "Check these results.\n" + notes)
                    else:
                        checked = panel_complete(home, str(plan["verifier"].get("provider") or "deepseek"), str(plan["verifier"].get("model") or WORKER_MODEL), [{"role": "user", "content": "Check these results.\n" + notes}])
                    plan["verifier"]["output"] = str(checked.get("text") or "")
                    plan["verifier"]["status"] = "done" if plan["verifier"]["output"] else "error"
                    plan["verifier"]["log"] = plan["verifier"]["output"] or str(checked.get("error") or "")
                    plan["synthesis"]["output"] = plan["verifier"]["output"]
                    plan["synthesis"]["status"] = plan["verifier"]["status"]
            finally:
                finish_workers(record, workers)
                save_swarm(home, record)

        threading.Thread(target=work, daemon=True).start()
        reply = (
            f"Swarm started. {len(workers)} workers, then a verifier, then the synthesis. Extra rows wait their turn.\n\n"
            f"{marker(record['id'])}"
        )
        from hermes_swarm.hermes_transcript import append_turn, bind_thread, db_for_profile, resolve_chat_target

        agent = self.directory.agents[profile]
        api_profile, session_id = resolve_chat_target(home, agent)
        db = db_for_profile(home, api_profile)
        bind_thread(db, session_id, agent.id, self.directory.chat_id, agent.topic_id)
        append_turn(db, session_id, message.strip(), reply, home=home, agent_id=agent.id, run_id=progress or "", session_source="panel")
        return {"model": WORKER_MODEL, "reply": reply, "run_id": progress or "", "swarm_id": record["id"]}

    def _access_view(self) -> None:
        from hermes_swarm.access_mode import AccessModeError, read_access

        agent = (parse_qs(urlparse(self.path).query).get("agent") or [self.directory.current or "general"])[0]
        try:
            self._json(200, read_access(self._home(), agent))
        except AccessModeError as exc:
            raise BotUIError(str(exc)) from exc

    def _access_save(self) -> None:
        from hermes_swarm.access_mode import AccessModeError, write_access

        body = self._read_json()
        agent = str(body.get("agent") or self.directory.current or "general")
        if agent not in self.directory.agents and agent not in {"general", "default"}:
            raise BotUIError("That profile is not available.")
        confirm = body.get("confirm_sends") if "confirm_sends" in body else None
        try:
            saved = write_access(self._home(), agent, str(body.get("mode") or ""), confirm)
        except AccessModeError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, saved)

    def _chat_approval(self) -> None:
        body = self._read_json()
        run_id = str(body.get("run_id") or "").strip()
        choice = str(body.get("choice") or "").strip().lower()
        profile = str(body.get("agent") or "general").strip()
        if not re.fullmatch(r"run_[A-Za-z0-9_-]{8,80}", run_id):
            raise BotUIError("That approval is no longer active.")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,32}", choice):
            raise BotUIError("Choose approve or deny.")
        from hermes_swarm.hermes_transcript import api_profile

        root = profile_api_root(self.api_base, api_profile(profile))
        request = urllib.request.Request(
            f"{root}/v1/runs/{run_id}/approval",
            data=json.dumps({"choice": choice}).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with getattr(self, "urlopen", urllib.request.urlopen)(request, timeout=20) as response:
                raw = response.read()
                status = int(getattr(response, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            raise BotUIError("The gateway did not accept that approval.") from exc
        except Exception as exc:
            raise BotUIError("The gateway did not accept that approval.") from exc
        if status >= 400:
            raise BotUIError("The gateway did not accept that approval.")
        del raw
        self._json(200, {"ok": True, "choice": choice})

    def _chat(self) -> None:
        from hermes_swarm.hermes_transcript import reset_panel_conversation

        self._chat_conversation = ""
        self._chat_conv_session = ""
        self._chat_conv_token = None
        self._chat_fail_profile = ""
        self._chat_fail_progress = ""
        self._chat_fail_message = ""
        try:
            self._chat_impl()
        except Exception as exc:
            self._record_chat_failure(exc)
            raise
        finally:
            conv_token = getattr(self, "_chat_conv_token", None)
            if conv_token is not None:
                reset_panel_conversation(conv_token)
                self._chat_conv_token = None

    def _apply_chat_conversation(self, profile: str):
        """Route this turn into a user-created panel conversation, when one is selected."""
        from hermes_swarm.hermes_transcript import api_profile, is_registered_panel_chat, parse_composite, set_panel_conversation

        composite = str(getattr(self, "_chat_conversation", "") or "").strip()
        if not composite or profile not in self.directory.agents:
            return None
        home = getattr(self, "hermes_home", None)
        try:
            conv_profile, session_id = parse_composite(composite)
        except ValueError:
            return None
        if conv_profile != api_profile(profile) or not is_registered_panel_chat(home, profile, session_id):
            return None
        self._chat_conv_session = session_id
        return set_panel_conversation(profile, session_id)

    def _record_chat_failure(self, exc: BaseException) -> None:
        """A failed chat turn must show its error in the conversation and stop 'thinking'."""
        import sqlite3

        profile = str(getattr(self, "_chat_fail_profile", "") or "")
        progress = str(getattr(self, "_chat_fail_progress", "") or "")
        message = str(getattr(self, "_chat_fail_message", "") or "")
        home = getattr(self, "hermes_home", None)
        text = (str(exc) or exc.__class__.__name__).strip()
        if "524" in text:
            text = f"{text} (the model took too long to respond)"
        error_text = f"Error: {text}"[:1500]
        if progress and home is not None:
            try:
                self._write_progress(progress, "error", detail=error_text[:200], label=error_text[:200])
            except Exception:
                pass
        if home is None or not profile or profile not in self.directory.agents:
            return
        try:
            from hermes_swarm.hermes_transcript import (
                append_assistant_note,
                append_user_message,
                db_for_profile,
                resolve_chat_target,
            )

            agent_obj = self.directory.agents[profile]
            api_profile, session_id = resolve_chat_target(Path(home), agent_obj)
            db = db_for_profile(Path(home), api_profile)
            if not db.is_file():
                return
            if message.strip():
                stored = False
                try:
                    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as con:
                        if progress:
                            stored = con.execute(
                                "select 1 from messages where session_id = ? and role = 'user' and platform_message_id = ? limit 1",
                                (session_id, f"panel-user:{progress}"),
                            ).fetchone() is not None
                        if not stored:
                            row = con.execute(
                                "select role, content from messages where session_id = ? and role in ('user', 'assistant') "
                                "and ifnull(active, 1) = 1 order by id desc limit 1",
                                (session_id,),
                            ).fetchone()
                            stored = bool(row and row[0] == "user" and str(row[1] or "").strip() == message.strip())
                except sqlite3.Error:
                    stored = False
                if not stored:
                    append_user_message(
                        db,
                        session_id,
                        message,
                        key=f"panel-user:{progress}" if progress else f"panel-user-error:{time.time()}",
                    )
            append_assistant_note(db, session_id, error_text, key=f"panel-error:{progress}" if progress else "")
        except Exception:
            pass

    def _chat_impl(self) -> None:
        import time as time_mod

        from hermes_swarm.attachments import AttachmentError, citation, load_staged
        from hermes_swarm.run_log import add_step, begin_run, finish_run

        profile, message, session_key, files, staged, progress, client_model = self._read_chat_body()
        self._chat_fail_profile = profile
        self._chat_fail_progress = progress
        self._chat_fail_message = message
        self._chat_conv_token = self._apply_chat_conversation(profile)
        home_note = getattr(self, "hermes_home", None)
        if getattr(self, "_chat_conv_session", "") and home_note is not None:
            try:
                from hermes_swarm.hermes_transcript import note_panel_conversation_message

                note_panel_conversation_message(Path(home_note), profile, self._chat_conv_session, message)
            except Exception:
                pass
        elif home_note is not None and profile in self.directory.agents and not str(getattr(self, "_chat_conversation", "") or "").strip():
            try:
                from hermes_swarm.hermes_transcript import note_main_conversation_message

                note_main_conversation_message(Path(home_note), self.directory.agents[profile], message)
            except Exception:
                pass
        operator_message = message
        session_key = session_key or f"panel:{profile or 'general'}"
        home = getattr(self, "hermes_home", None)
        if profile in self.directory.agents and (message or files or staged):
            mark_agent_talked(home or self.directory.hermes_home, profile)
        if home is not None and profile and self.api_key:
            from hermes_swarm.profile_provider import copy_profile_env_key, copy_profile_gateway_key, resolve_profile_env_key

            try:
                copy_profile_gateway_key(Path(home), profile, self.api_key)
                civitai_key = resolve_profile_env_key(Path(home), "CIVITAI_API_KEY")
                if civitai_key:
                    copy_profile_env_key(Path(home), profile, "CIVITAI_API_KEY", civitai_key)
            except Exception:
                pass
        secrets = self._run_log_secrets()
        busy = self._claim_agent_run(profile, progress) if progress else ""
        if not busy and home is not None and profile:
            try:
                from hermes_swarm.media_library import clear_agent_stopped

                clear_agent_stopped(Path(home), profile)
            except Exception:
                pass
        if busy and progress:
            slot = self._run_slot(busy)
            run_id = str(slot.get("run_id") or "")
            plain = bool(message.strip()) and not files and not staged
            if plain and run_id:
                from hermes_swarm.gateway_runs import steer_run

                accepted = steer_run(
                    self.api_base,
                    self.api_key,
                    str(slot.get("profile") or "default"),
                    run_id,
                    message.strip(),
                    getattr(self, "urlopen", urllib.request.urlopen),
                )
                self._json(200, {"accepted": accepted, "steered": True, "reason": "" if accepted else "finished"})
                return
            self._json(200, {"accepted": False, "steered": True, "reason": "finished"})
            return
        self._active_run = (profile, progress) if progress else None
        self._last_chat_run_id = progress or ""
        prepared = None
        model = ""
        ok = False
        cached_hit = False
        last_error = ""
        try:
            if profile not in self.directory.agents or (
                not message and not files and not staged and not getattr(self, "_chat_saved_ref", "")
            ):
                raise BotUIError("agent and message are required")
            handoff = self._swarm_handoff(message, home)
            if handoff:
                message = handoff
                operator_message = handoff
            council_reply = None if handoff else self._council_turn(profile, message, progress, home)
            if council_reply is not None:
                ok = True
                model = str(council_reply.get("model") or "")
                self._json(200, council_reply)
                return
            swarm_reply = self._swarm_turn(profile, message, progress, home)
            if swarm_reply is not None:
                ok = True
                model = str(swarm_reply.get("model") or "")
                self._json(200, swarm_reply)
                return
            model = self._panel_chat_model(session_key, client_model, profile)
            want_sse = "text/event-stream" in str(self.headers.get("Accept") or "").lower()
            runpod_reply = self._runpod_chat_turn(
                home, profile, model, message, progress, session_key, want_sse=want_sse, staged=staged, files=files,
                saved_ref=getattr(self, "_chat_saved_ref", ""),
            )
            if runpod_reply is not None:
                ok = True
                if getattr(self, "_sse_open", False):
                    self._sse_event("done", runpod_reply)
                    self._close_sse()
                else:
                    self._json(200, runpod_reply)
                return
            catalog_rows: list = []
            try:
                catalog_rows = self._models_view().get("models") or []
            except Exception:
                catalog_rows = []
            from hermes_swarm.model_guarantee import panel_model_gate

            gate = panel_model_gate(home, model, api_key=self.api_key, catalog=catalog_rows)
            if not gate.get("ok"):
                if progress and home is not None and profile in self.directory.agents:
                    begin_run(home, profile, progress, model=model, message=message, secrets=secrets)
                    add_step(
                        home,
                        profile,
                        progress,
                        "model",
                        "error",
                        model=model,
                        error=str(gate.get("reason") or "model unavailable"),
                        secrets=secrets,
                    )
                    finish_run(home, profile, progress, ok=False, model=model, error=str(gate.get("reason") or ""), secrets=secrets)
                    self._active_run = None
                from hermes_swarm.model_guarantee import suggest_similar_models

                alt = suggest_similar_models(model, catalog_rows, limit=4) if catalog_rows else []
                self._reject_model_unavailable(
                    requested=model,
                    reason=str(gate.get("reason") or "Model is not available."),
                    suggestions=alt,
                )
                return
            if progress and home is not None and profile in self.directory.agents:
                from hermes_swarm.hermes_transcript import (
                    db_for_profile,
                    load_panel_export_links,
                    load_panel_run_links,
                    message_id_for_run,
                    read_transcript_page,
                    resolve_chat_target,
                )

                prior_id = message_id_for_run(home, profile, progress)
                if prior_id:
                    agent_obj = self.directory.agents[profile]
                    api_profile, session_id = resolve_chat_target(home, agent_obj)
                    page = read_transcript_page(
                        db_for_profile(home, api_profile),
                        session_id,
                        limit=40,
                        run_links=load_panel_run_links(home, profile),
                        export_links=load_panel_export_links(home, profile),
                    )
                    messages = page.get("messages") or []
                    assistant = next(
                        (row for row in messages if str(row.get("id") or "") == prior_id and row.get("role") == "assistant"),
                        None,
                    )
                    if assistant and (assistant.get("text") or "").strip():
                        cached = {
                            "model": model,
                            "reply": str(assistant.get("text") or ""),
                            "session": session_id,
                            "run_id": progress,
                            "message_id": prior_id,
                            "export": assistant.get("export"),
                        }
                        cached_hit = True
                        self._json(200, cached)
                        return
                begin_run(home, profile, progress, model=model, message=message, secrets=secrets)
            if staged:
                if home is None:
                    raise BotUIError("Attachments were not saved")
                started = time_mod.time()
                try:
                    prepared = load_staged(home, staged)
                except AttachmentError as exc:
                    if progress and home is not None:
                        add_step(home, profile, progress, "staging", "error", error=str(exc), secrets=secrets)
                    raise BotUIError(str(exc)) from None
                if progress and home is not None:
                    names = ", ".join(Path(item[0]).name for item in prepared[:4])
                    add_step(
                        home,
                        profile,
                        progress,
                        "staging",
                        "ok",
                        detail=f"{len(prepared)} file(s): {names}",
                        ms=(time_mod.time() - started) * 1000,
                        secrets=secrets,
                    )
            if not files and not prepared:
                record = self._study_record_reply(profile, message, progress or "")
                if record is not None:
                    ok = True
                    if progress and home is not None:
                        add_step(home, profile, progress, "reply", "ok", detail="study ledger", secrets=secrets)
                    record["run_id"] = progress
                    self._json(200, record)
                    return
            if os.environ.get("HERMES_SWARM_BOT_DEMO") == "1" and not files and not prepared:
                ok = True
                self._json(200, {"model": model, "reply": f"pong\n\n```python\nprint({profile!r})\n```", "run_id": progress})
                return
            provider = self._chat_provider(model)
            images: list = []
            vision = {"seal": "", "error": "", "read": 0, "images": 0, "models": []}
            self._run_log_ctx = (home, profile, progress, secrets) if progress and home is not None else None
            if files or prepared:

                def report(event: dict) -> None:
                    self._chat_raise_if_cancelled(progress)
                    fields = dict(event)
                    phase = str(fields.pop("phase", None) or "reading")
                    self._write_progress(progress, phase, **fields)
                    if progress and home is not None:
                        read = int(fields.get("read") or 0)
                        total = int(fields.get("images") or fields.get("files") or 0)
                        detail = f"reading {read}/{total}" if total else phase
                        add_step(
                            home,
                            profile,
                            progress,
                            "vision",
                            "ok",
                            detail=detail,
                            model=str(fields.get("model") or ""),
                            secrets=secrets,
                        )

                message, images, vision = self._with_files(
                    message,
                    files,
                    provider,
                    model,
                    session_key,
                    prepared=prepared,
                    on_progress=report,
                    cancel_token=progress,
                )
                self._chat_raise_if_cancelled(progress)
                if vision.get("error") and progress and home is not None:
                    add_step(home, profile, progress, "vision", "error", error=str(vision.get("error")), secrets=secrets)
            self._write_progress(progress, "thinking", model=model, images=vision.get("images") or 0, files=len(prepared or files))
            stop = threading.Event()
            threading.Thread(
                target=self._phase_timer,
                args=(progress, model, stop, vision.get("images") or 0, len(prepared or files)),
                daemon=True,
            ).start()
            prefix = ""
            if vision.get("error"):
                prefix = "Gemini vision: " + str(vision["error"])
            model_started = time_mod.time()
            if progress and home is not None:
                skill_hits = [token for token in (message or "").split() if token.startswith("/")][:4]
                add_step(
                    home,
                    profile,
                    progress,
                    "model",
                    "running",
                    model=model,
                    detail="skills " + ", ".join(skill_hits) if skill_hits else "",
                    secrets=secrets,
                )
            if vision.get("read"):
                images = []
            try:
                catalog_rows = []
                try:
                    catalog_rows = self._models_view().get("models") or []
                except Exception:
                    catalog_rows = []

                def chat_progress_hook(phase: str, model_name: str) -> None:
                    if not progress:
                        return
                    image_count = int(vision.get("images") or 0)
                    file_count = len(prepared or files)
                    self._write_progress(progress, phase, model=model_name, images=image_count, files=file_count)
                    if home is None or phase not in {"evaluating", "correcting"}:
                        return
                    add_step(
                        home,
                        profile,
                        progress,
                        "qa" if phase == "evaluating" else "correction",
                        "running",
                        model=model_name,
                        detail="QA Judge is reviewing the reply." if phase == "evaluating" else "Applying QA feedback.",
                        secrets=secrets,
                    )

                self._chat_raise_if_cancelled(progress)
                file_names = ", ".join(Path(item[0]).name for item in (prepared or []))
                user_display = "\n".join(part for part in (operator_message.strip(), file_names) if part)
                stream_sink = None
                if getattr(self, "_want_stream", False):
                    self._open_sse()

                    def stream_sink(info: dict, progress=progress, model=model) -> None:
                        self._apply_stream_event(info, progress, model, profile, home, secrets)

                from hermes_swarm.turn_export import should_defer_ui_reverse_build_export

                study_images = any(
                    Path(item[0]).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".zip"}
                    for item in (prepared or [])
                )
                skip_chat_export = should_defer_ui_reverse_build_export(
                    profile,
                    operator_message,
                    has_study_images=study_images,
                )

                result = answer_agent(
                    self.directory,
                    home,
                    self.directory.agents[profile],
                    message,
                    api_base=self.api_base,
                    api_key=self.api_key,
                    opener=getattr(self, "urlopen", urllib.request.urlopen),
                    images=images,
                    session_key=session_key,
                    principal_model=model,
                    reply_prefix=prefix,
                    reply_footer=str(vision.get("seal") or ""),
                    qa=bool(getattr(self, "_qa_this_turn", False)),
                    files=[Path(item[0]).name for item in (prepared or [])],
                    run_id=progress or "",
                    catalog_models=catalog_rows,
                    progress_hook=chat_progress_hook if progress else None,
                    user_display=user_display,
                    skip_chat_export=skip_chat_export,
                    stream_sink=stream_sink,
                )
            except BotUIError as exc:
                if progress and home is not None:
                    add_step(
                        home,
                        profile,
                        progress,
                        "model",
                        "error",
                        model=model,
                        error=str(exc),
                        ms=(time_mod.time() - model_started) * 1000,
                        secrets=secrets,
                    )
                if str(exc) == "gateway api is not configured":
                    payload = self._error_payload(str(exc))
                    payload["model"] = model
                    self._json(503, payload)
                    return
                raise
            finally:
                stop.set()
            if progress and home is not None:
                usage = result.get("tokens") if isinstance(result.get("tokens"), dict) else {}
                add_step(
                    home,
                    profile,
                    progress,
                    "model",
                    "ok",
                    model=result.get("model") or model,
                    ms=(time_mod.time() - model_started) * 1000,
                    tokens={
                        "prompt": int(usage.get("prompt") or 0),
                        "completion": int(usage.get("completion") or 0),
                    },
                    cost=str(result.get("cost") or ""),
                    secrets=secrets,
                )
            qa_block = result.get("qa") if isinstance(result.get("qa"), dict) else None
            if progress and home is not None and qa_block:
                for step in qa_block.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    tokens = step.get("tokens") if isinstance(step.get("tokens"), dict) else {}
                    add_step(
                        home,
                        profile,
                        progress,
                        str(step.get("name") or "qa"),
                        "ok",
                        model=str(step.get("model") or ""),
                        cost=str(step.get("cost") or ""),
                        tokens={
                            "prompt": int(tokens.get("prompt") or 0),
                            "completion": int(tokens.get("completion") or 0),
                        },
                        detail=str((result.get("qa") or {}).get("verdict") or ""),
                        secrets=secrets,
                    )
            if prepared:
                line = citation(prepared, browse_id=staged or "")
                if line and line not in (result.get("reply") or ""):
                    result["reply"] = ((result.get("reply") or "").rstrip() + "\n\n" + line).strip()
                if profile == "ui-reverse":
                    if progress and home is not None:
                        add_step(home, profile, progress, "study", "running", detail="BUILD.md background", secrets=secrets)
                    self._start_study_from_files(
                        prepared,
                        message_id=str(result.get("message_id") or ""),
                        operator_message=operator_message,
                    )
            self._write_progress(progress, "typing", model=model, images=vision.get("images") or 0, files=len(prepared or []))
            if progress and home is not None:
                add_step(home, profile, progress, "reply", "ok", detail=(result.get("reply") or "")[:120], secrets=secrets)
            result["vision"] = {
                "seal": vision.get("seal") or "",
                "error": vision.get("error") or "",
                "read": vision.get("read") or 0,
                "images": vision.get("images") or 0,
                "models": vision.get("models") or [],
            }
            result["run_id"] = progress
            result["pending_steer"] = list(self._run_slot(progress).get("pending_steer") or []) if progress else []
            ok = True
            self._last_chat_run_id = ""
            if getattr(self, "_sse_open", False):
                self._sse_event("done", result)
                self.close_connection = True
            else:
                self._json(200, result)
        except Exception as exc:
            last_error = str(exc)
            raise
        finally:
            if progress:
                self._release_agent_run(profile, progress)
            if getattr(self, "_sse_open", False):
                self.close_connection = True
            self._close_sse()
            self._run_log_ctx = None
            if progress:
                self._chat_cancel_flags().pop(progress, None)
            if not cached_hit and progress and home is not None and profile in self.directory.agents:
                finish_run(home, profile, progress, ok=ok, model=model, error=last_error, secrets=secrets)
            self._active_run = None
            if ok:
                self._last_chat_run_id = ""

    def _phase_timer(self, token: str, model: str, stop: threading.Event, images: int, files: int) -> None:
        """Refresh elapsed time. Do not rotate the label; that made the status blink."""
        while not stop.wait(1):
            home = getattr(self, "hermes_home", None)
            path = home / "swarm-bot" / "progress" / f"{token}.json" if home is not None else None
            phase = "thinking"
            if path is not None and path.is_file():
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    current = {}
                if isinstance(current, dict) and current.get("phase"):
                    phase = str(current.get("phase"))
            self._write_progress(token, phase, model=model, images=images, files=files)

    def _start_study_from_files(
        self,
        prepared: list,
        *,
        message_id: str = "",
        operator_message: str = "",
    ) -> None:
        """UI Reverse writes BUILD.md from the images that just arrived with the chat."""
        images = []
        notes = []
        for name, _data, host, _container in prepared:
            suffix = Path(name).suffix.lower()
            if not host:
                continue
            if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
                images.append((name, host))
            elif suffix in {".md", ".txt"}:
                notes.append((name, host))
        if not images:
            return
        from hermes_swarm.study_activity import clear_study, study_is_live, touch_study

        home = self._study_home()
        self._reconcile_study_state()
        state = self.study_state
        if study_is_live(home, state):
            return
        inbox = home / "ui-reverse" / "inbox" / f"panel-{time.strftime('%Y%m%d%H%M%S')}"
        inbox.mkdir(parents=True, exist_ok=True)
        for name, host in images + notes:
            target = inbox / Path(name).name
            if not target.exists():
                shutil.copyfile(host, target)
        options = self._study_options()
        model = options["reason_model"]
        output = home / "ui-reverse" / "out" / "panel-latest"
        state.clear()
        state.update(
            {
                "state": "running",
                "reason_model": model,
                "vision_model": options["vision_model"],
                "review_model": options["review_model"],
                "reasoning_effort": options["reasoning_effort"],
            }
        )
        touch_study(home, phase="starting", detail=inbox.name)

        def job() -> None:
            try:
                result = self._run_uploaded_study(inbox, output, model, options)
                ledger = result.get("ledger") if isinstance(result.get("ledger"), dict) else None
                if ledger is not None:
                    save_last_ledger(home, ledger)
                summary = str(result.get("summary") or "")
                state.update(
                    {
                        "state": "ready",
                        "screens": result.get("screens", 0),
                        "skipped": result.get("skipped") or [],
                        "reason_model": result.get("reason_model") or model,
                        "vision_model": result.get("vision_model") or options["vision_model"],
                        "review_model": result.get("review_model") or options["review_model"],
                        "reasoning_effort": result.get("reasoning_effort") or options["reasoning_effort"],
                        "summary": summary,
                    }
                )
                if summary:
                    self._remember_study(summary)
                build_path = output / "BUILD.md"
                if message_id and build_path.is_file():
                    from hermes_swarm.turn_export import promote_study_build_export

                    promote_study_build_export(
                        home,
                        "ui-reverse",
                        message_id,
                        operator_message,
                        build_path,
                    )
            except Exception as exc:
                text = str(exc)
                key = getattr(self, "api_key", "") or ""
                if key and key in text:
                    text = "study failed"
                state.update({"state": "error", "error": text[:240]})
            finally:
                clear_study(home)

        threading.Thread(target=job, daemon=True).start()

    def _study_record_reply(self, profile: str, message: str, run_id: str = "") -> dict[str, str] | None:
        """File and model questions on UI Reverse are read from the study record."""
        if profile != "ui-reverse" or not asks_study_record(message):
            return None
        home = getattr(self, "hermes_home", None)
        config = self._study_options()
        ledger = load_last_ledger(home) if home is not None else None
        reply = ledger_reply(ledger, config)
        session_id = "ui-reverse"
        agent = self.directory.agents.get("ui-reverse")
        principal = self.directory.active_model(f"panel:{profile}")
        ledger_label = "ui-reverse study ledger"
        footer = f"Model for this turn: {ledger_label} · Principal panel model: {principal}."
        if "Model for this turn:" not in reply:
            reply = reply.rstrip() + "\n\n" + footer
        if home is not None and agent is not None:
            from hermes_swarm.hermes_transcript import append_turn, bind_thread, db_for_profile, resolve_chat_target, save_panel_run_link

            api_profile, session_id = resolve_chat_target(home, agent)
            principal = self.directory.active_model(session_id)
            db = db_for_profile(home, api_profile)
            bind_thread(db, session_id, agent.id, self.directory.chat_id, agent.topic_id)
            message_id = append_turn(db, session_id, message, reply)
            if message_id and run_id:
                save_panel_run_link(home, agent.id, message_id, run_id)
        return {
            "model": principal,
            "served_model": ledger_label,
            "served_provider": "ui-reverse",
            "reply": reply,
            "session": session_id,
            "run_id": run_id,
        }

    def _complete(self, request: urllib.request.Request) -> tuple[str, str]:
        """Call the gateway twice when the first attempt does not return text."""
        reply, failure, _runtime = gateway_reply(request, getattr(self, "urlopen", urllib.request.urlopen), self.api_key)
        return reply, failure

    def _session_override(self, body: dict) -> tuple[str, str]:
        composite = str(body.get("session") or "").strip()
        if not composite:
            return "", ""
        from hermes_swarm.hermes_transcript import parse_composite

        try:
            return parse_composite(composite)
        except ValueError as exc:
            raise BotUIError("invalid session") from exc

    def _transcript_clear(self) -> None:
        from hermes_swarm.hermes_transcript import clear_panel_session_context

        body = self._read_json()
        profile = str(body.get("agent") or "")
        if profile not in self.directory.agents or profile == "captain-first-mate":
            raise BotUIError("agent is required")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("hermes home is not configured")
        stored_profile, session_id = self._session_override(body)
        try:
            payload = clear_panel_session_context(
                home,
                self.directory.agents[profile],
                profile=stored_profile,
                session_id=session_id,
            )
        except ValueError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, payload)

    def _transcript_delete(self) -> None:
        from hermes_swarm.hermes_transcript import delete_panel_message

        body = self._read_json()
        profile = str(body.get("agent") or "")
        message_id = str(body.get("message_id") or body.get("id") or "").strip()
        if profile not in self.directory.agents or profile == "captain-first-mate":
            raise BotUIError("agent is required")
        if not message_id.isdigit():
            raise BotUIError("message_id is required")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("hermes home is not configured")
        stored_profile, session_id = self._session_override(body)
        try:
            payload = delete_panel_message(
                home,
                self.directory.agents[profile],
                message_id,
                profile=stored_profile,
                session_id=session_id,
            )
        except ValueError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, payload)

    def _conversation_manage(self, path: str) -> None:
        from hermes_swarm.hermes_transcript import (
            create_panel_conversation,
            delete_panel_conversation,
            rename_panel_conversation,
        )

        body = self._read_json()
        profile = str(body.get("agent") or "").strip()
        if profile not in self.directory.agents or profile == "captain-first-mate":
            raise BotUIError("agent is required")
        home = getattr(self, "hermes_home", None)
        if home is None:
            raise BotUIError("hermes home is not configured")
        agent = self.directory.agents[profile]
        action = path.rsplit("/", 1)[-1]
        try:
            if action in {"new", "conversations"}:
                payload = create_panel_conversation(Path(home), agent, str(body.get("title") or ""))
            elif action == "rename":
                payload = rename_panel_conversation(
                    Path(home), agent, str(body.get("id") or body.get("conversation") or ""), str(body.get("title") or "")
                )
            else:
                payload = delete_panel_conversation(Path(home), agent, str(body.get("id") or body.get("conversation") or ""))
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, payload)

    def _conversations(self) -> None:
        from hermes_swarm.hermes_transcript import list_sessions, merge_panel_conversations

        query = parse_qs(urlparse(self.path).query)
        profile = (query.get("agent") or [""])[0].strip()
        source = (query.get("source") or [""])[0].strip().lower()
        if profile in {"*", "all"}:
            profile = ""
        if profile == "captain-first-mate":
            raise BotUIError("agent is not available")
        if profile and profile not in self.directory.agents:
            raise BotUIError("unknown agent")
        home = getattr(self, "hermes_home", None)
        rows: list[dict] = []
        if home is not None:
            rows = list_sessions(
                home,
                agent_id=profile or None,
                agents=list(self.directory.agents.values()),
            )
        if home is not None:
            rows = merge_panel_conversations(home, profile or None, rows)
            try:
                from hermes_swarm.hermes_transcript import main_conversation_title

                for row in rows:
                    owner = str(row.get("agent") or "")
                    if row.get("canonical") and owner in self.directory.agents and not str(row.get("title") or "").strip():
                        row["title"] = main_conversation_title(Path(home), self.directory.agents[owner])
                    if row.get("canonical"):
                        row["renamable"] = True
            except Exception:
                pass
        if source and source not in {"*", "all"}:
            rows = [row for row in rows if str(row.get("badge") or "") == source]
        self._json(200, {"conversations": rows})

    def _transcript(self) -> None:
        from hermes_swarm.hermes_transcript import (
            SKIP_PROFILES,
            composite_id,
            db_for_profile,
            load_panel_export_links,
            load_panel_run_links,
            parse_composite,
            read_transcript_page,
        )

        query = parse_qs(urlparse(self.path).query)
        profile = (query.get("agent") or [""])[0]
        if profile not in self.directory.agents or profile in SKIP_PROFILES:
            raise BotUIError("agent is required")
        agent = self.directory.agents[profile]
        home = getattr(self, "hermes_home", None)
        canonical_profile, canonical_session = resolve_chat_target(home, agent)
        composite = (query.get("session") or [""])[0].strip()
        if composite:
            try:
                api_profile, session_id = parse_composite(composite)
            except ValueError:
                self._json(400, {"error": "invalid session"})
                return
        else:
            api_profile, session_id = canonical_profile, canonical_session
        if api_profile in SKIP_PROFILES:
            raise BotUIError("agent is not available")
        raw_limit = (query.get("limit") or ["40"])[0]
        try:
            limit = max(1, min(int(raw_limit), 120))
        except ValueError:
            limit = 40
        before_raw = (query.get("before") or [""])[0].strip()
        before_id = int(before_raw) if before_raw.isdigit() else None
        page: dict[str, object] = {"messages": [], "has_more": False}
        if home is not None:
            run_links = None
            export_links = None
            if api_profile == canonical_profile and session_id == canonical_session:
                run_links = load_panel_run_links(home, profile)
                export_links = load_panel_export_links(home, profile)
            page = read_transcript_page(
                db_for_profile(home, api_profile),
                session_id,
                limit=limit,
                before_id=before_id,
                run_links=run_links,
                export_links=export_links,
            )
        messages = page.get("messages") or []
        for row in messages:
            if isinstance(row, dict) and "[[herdz-zip:" in str(row.get("text") or ""):
                row["text"] = _zip_marker_for_ui(str(row.get("text") or ""))
        if home is not None:
            try:
                from hermes_swarm.saved_refs import attach_user_inputs

                attach_user_inputs(Path(home), messages)
            except Exception:
                pass
        self._json(
            200,
            {
                "session": session_id,
                "profile": api_profile,
                "conversation": composite_id(api_profile, session_id),
                "canonical": api_profile == canonical_profile and session_id == canonical_session,
                "conversation_title": _conversation_title_for_ui(
                    home, self.directory.agents.get(profile), api_profile, session_id,
                    api_profile == canonical_profile and session_id == canonical_session,
                ),
                "messages": page.get("messages") or [],
                "has_more": bool(page.get("has_more")),
            },
        )

    def _bearer_matches(self, name: str) -> bool:
        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        expected = read_named_secret(name, home)
        if len(expected) < 16:
            return False
        header = self.headers.get("Authorization") or ""
        if not header.lower().startswith("bearer "):
            return False
        given = header[7:].strip()
        if len(given) != len(expected):
            return False
        return hmac.compare_digest(given, expected)

    def _captain_auth(self) -> bool:
        return self._panel_or_bearer()

    def _captain_fail(self, exc: Exception) -> None:
        from hermes_swarm.captain import CaptainError

        running = getattr(exc, "container_running", None)
        payload = {"error": str(exc)}
        if running is not None:
            payload["container_running"] = running
        status = 503 if isinstance(exc, CaptainError) and running is False else 400
        self._json(status, payload)

    def _captain_get(self, path: str) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm import captain

        try:
            if path == "/api/captain/lanes" or path == "/api/captain/status":
                payload = captain.captain_status()
                spaces = list(payload.get("spaces") or [])
                try:
                    for row in (self.captain_hub.snapshot().get("captains") or []):
                        spaces.append({
                            "id": str(row.get("id") or ""),
                            "kind": "local",
                            "name": str(row.get("name") or row.get("id") or "local"),
                            "online": str(row.get("status") or "") == "online",
                        })
                except Exception:
                    pass
                payload["spaces"] = spaces
                if path == "/api/captain/status":
                    payload = self._merge_cockpit_status(payload)
                self._json(200, payload)
                return
            if path == "/api/captain/global-terminal":
                query = parse_qs(urlparse(self.path).query)
                lines = int((query.get("lines") or ["120"])[0] or "120")
                self._json(200, captain.global_terminal(lines))
                return
            if path == "/api/captain/main":
                query = parse_qs(urlparse(self.path).query)
                lines = int((query.get("lines") or ["120"])[0] or "120")
                self._json(200, captain.captain_main_output(lines))
                return
            agent_parts = path.strip("/").split("/")
            if len(agent_parts) == 4 and agent_parts[:3] == ["api", "captain", "agent-terminal"]:
                if agent_parts[3] == "captain-first-mate":
                    raise captain.CaptainError("agent is not available")
                query = parse_qs(urlparse(self.path).query)
                lines = int((query.get("lines") or ["120"])[0] or "120")
                self._json(200, captain.agent_terminal(agent_parts[3], lines))
                return
            if path == "/api/captain/swarms":
                self._json(200, captain.list_swarms())
                return
            council_parts = path.strip("/").split("/")
            if len(council_parts) == 4 and council_parts[:3] == ["api", "captain", "council"]:
                self._json(200, captain.swarm_status(council_parts[3]))
                return
            swarm_parts = path.strip("/").split("/")
            if len(swarm_parts) == 4 and swarm_parts[:3] == ["api", "captain", "swarms"]:
                self._json(200, captain.swarm_status(swarm_parts[3]))
                return
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:3] == ["api", "captain", "lanes"] and parts[4] == "output":
                query = parse_qs(urlparse(self.path).query)
                lines = int((query.get("lines") or ["120"])[0] or "120")
                self._json(200, captain.read_lane(parts[3], lines))
                return
            if len(parts) >= 4 and parts[:3] == ["api", "captain", "preview"]:
                project = parts[3]
                rel = "/".join(parts[4:])
                if not rel and not urlparse(self.path).path.endswith("/"):
                    self.send_response(302)
                    self.send_header("Location", f"/api/captain/preview/{project}/")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                target = captain.resolve_preview_file(captain.workspaces_root(), project, rel)
                import mimetypes

                mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                if target.suffix == ".js":
                    mime = "application/javascript"
                elif target.suffix == ".svg":
                    mime = "image/svg+xml"
                self._send(200, target.read_bytes(), mime)
                return
            self._json(404, {"error": "not found"})
        except Exception as exc:
            self._captain_fail(exc)

    def _captain_post(self, path: str) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm import captain

        try:
            body = self._read_json()
            if path == "/api/captain/command":
                from hermes_swarm.captain_cockpit import route_command

                self._json(200, route_command(self._study_home(), body if isinstance(body, dict) else {}))
                return
            if path == "/api/captain/pause":
                self._json(200, self._cockpit_call("pause"))
                return
            if path == "/api/captain/resume":
                self._json(200, self._cockpit_call("resume"))
                return
            if path == "/api/captain/refresh":
                self._json(200, self._cockpit_call("refresh"))
                return
            if path == "/api/captain/sync":
                self._json(200, self._cockpit_call("sync"))
                return
            if path == "/api/captain/compact":
                from hermes_swarm.captain_cockpit import compact

                self._json(200, compact(self._study_home(), reason=str(body.get("reason") or "manual")))
                return
            if path == "/api/captain/skills/reload":
                from hermes_swarm.captain_cockpit import reload_skills

                self._json(200, reload_skills(self._study_home()))
                return
            if path == "/api/captain/handoff":
                from hermes_swarm.captain_supervisor import handoff

                self._json(200, handoff(self._study_home(), reason=str(body.get("reason") or "manual")))
                return
            if path == "/api/captain/model":
                from hermes_swarm.captain_supervisor import set_model

                self._json(200, set_model(self._study_home(), str(body.get("model") or "")))
                return
            if path == "/api/captain/reload":
                from hermes_swarm.captain_supervisor import reload_captain

                self._json(200, reload_captain(self._study_home()))
                return
            if path == "/api/captain/start":
                started = captain.start_captain()
                try:
                    from hermes_swarm.captain_cockpit import resume

                    resume(self._study_home())
                except Exception:
                    pass
                self._json(200, self._merge_cockpit_status(started))
                return
            if path == "/api/captain/stop":
                stopped = captain.stop_captain()
                try:
                    from hermes_swarm.captain_cockpit import mark_stopped

                    mark_stopped(self._study_home())
                except Exception:
                    pass
                self._json(200, self._merge_cockpit_status(stopped))
                return
            if path == "/api/captain/global-terminal/send":
                self._json(200, captain.send_terminal("global-cmd", str(body.get("text") or "")))
                return
            if path == "/api/captain/global-terminal/keys":
                self._json(200, captain.send_keys("global-cmd", text=str(body.get("text") or ""), key=str(body.get("key") or ""), enter=bool(body.get("enter"))))
                return
            if path == "/api/captain/mission-memory":
                from hermes_swarm.captain_memory import append_instruction, inspect

                home = self._study_home()
                project = str(body.get("project") or "mission")
                text = str(body.get("text") or body.get("instruction") or "")
                if text:
                    saved = append_instruction(home, text, project=project, mode=str(body.get("mode") or ""), source="panel")
                    self._json(200, saved)
                    return
                self._json(200, inspect(home, project))
                return
            if path == "/api/captain/session/send":
                session = str(body.get("session") or "captain-main")
                text = str(body.get("text") or "")
                self._json(200, captain.send_terminal(session, text))
                return
            if path == "/api/captain/main/send":
                text = str(body.get("text") or "")
                try:
                    from hermes_swarm.captain_memory import append_instruction, brief_for_prompt

                    home = self._study_home()
                    if text.strip():
                        append_instruction(home, text, project=str(body.get("project") or "mission"), source="captain")
                    brief = brief_for_prompt(home, str(body.get("project") or "mission"))
                    if brief and text.strip() and not text.strip().startswith("# Mission Brief"):
                        text = brief + "\n\nLatest instruction:\n" + text
                except Exception:
                    pass
                builtin = captain.handle_builtin(text)
                if builtin is not None:
                    self._json(200, {"ok": True, "session": "captain-main", "builtin": True, "output": builtin})
                    return
                if not captain.captain_running():
                    raise captain.CaptainError("Captain is stopped")
                self._json(200, captain.send_terminal("captain-main", text))
                return
            send_parts = path.strip("/").split("/")
            if len(send_parts) == 5 and send_parts[:3] == ["api", "captain", "agent-terminal"] and send_parts[4] == "send":
                if send_parts[3] == "captain-first-mate":
                    raise captain.CaptainError("agent is not available")
                session = captain.agent_session_name(send_parts[3])
                self._json(200, captain.send_terminal(session, str(body.get("text") or "")))
                return
            if len(send_parts) == 5 and send_parts[:3] == ["api", "captain", "agent-terminal"] and send_parts[4] == "keys":
                if send_parts[3] == "captain-first-mate":
                    raise captain.CaptainError("agent is not available")
                session = captain.agent_session_name(send_parts[3])
                self._json(200, captain.send_keys(session, text=str(body.get("text") or ""), key=str(body.get("key") or ""), enter=bool(body.get("enter"))))
                return
            if path == "/api/captain/lanes":
                agent = str(body.get("agent") or "")
                if agent == "captain-first-mate":
                    raise captain.CaptainError("agent is not available")
                prompt = str(body.get("prompt") or "") or None
                try:
                    from hermes_swarm.captain_memory import append_instruction

                    if prompt:
                        home = self._study_home()
                        project = str(body.get("project") or body.get("name") or "mission")
                        append_instruction(home, prompt, project="mission", source="lane")
                        if project != "mission":
                            append_instruction(home, prompt, project=project, source="lane")
                except Exception:
                    pass
                row = captain.create_lane(
                    str(body.get("name") or ""),
                    str(body.get("project") or "") or None,
                    prompt,
                    agent or None,
                )
                self._json(200, row)
                return
            if path == "/api/captain/swarm":
                agents = body.get("agents") if isinstance(body.get("agents"), list) else []
                body = dict(body)
                body["agents"] = [item for item in agents if str(item) != "captain-first-mate"]
                try:
                    from hermes_swarm.captain_memory import append_instruction

                    prompt = str(body.get("prompt") or "")
                    if prompt:
                        home = self._study_home()
                        append_instruction(home, prompt, project="mission", source="swarm")
                        name = str(body.get("name") or "")
                        if name and name != "mission":
                            append_instruction(home, prompt, project=name, source="swarm")
                except Exception:
                    pass
                self._json(200, captain.start_swarm(body))
                return
            stop_parts = path.strip("/").split("/")
            if len(stop_parts) == 5 and stop_parts[:3] == ["api", "captain", "swarms"] and stop_parts[4] == "stop":
                self._json(200, captain.stop_swarm(stop_parts[3]))
                return
            if len(stop_parts) == 5 and stop_parts[:3] == ["api", "captain", "council"] and stop_parts[4] == "dispatch":
                self._json(200, captain.dispatch_verdict(stop_parts[3], str(body.get("lane") or "")))
                return
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:3] == ["api", "captain", "lanes"] and parts[4] == "input":
                enter = body.get("enter")
                self._json(200, captain.send_input(parts[3], str(body.get("text") or ""), True if enter is None else bool(enter)))
                return
            if len(parts) == 5 and parts[:3] == ["api", "captain", "lanes"] and parts[4] == "keys":
                lane = captain.check_lane(parts[3])
                self._json(200, captain.send_keys(f"lane-{lane}", text=str(body.get("text") or ""), key=str(body.get("key") or ""), enter=bool(body.get("enter"))))
                return
            self._json(404, {"error": "not found"})
        except Exception as exc:
            self._captain_fail(exc)

    def _merge_cockpit_status(self, payload: dict) -> dict:
        try:
            from hermes_swarm.captain_cockpit import status as cockpit_status

            extra = cockpit_status(self._study_home())
        except Exception:
            return payload
        merged = dict(payload)
        for key in (
            "status",
            "label",
            "lanes_paused",
            "stopped",
            "active_model",
            "routing",
            "context",
            "last_compact_at",
            "last_handoff",
            "cockpit_lanes",
            "groups",
            "skills",
            "costs",
            "telemetry",
            "alerts",
            "models",
            "updated_at",
        ):
            if key in extra:
                merged[key] = extra[key]
        if extra.get("lanes_paused") and isinstance(merged.get("lanes"), list):
            merged["lanes"] = [
                {**row, "status": "paused" if str(row.get("status") or "") in {"running", "working"} else row.get("status")}
                for row in merged["lanes"]
            ]
        return merged

    def _cockpit_call(self, name: str) -> dict:
        from hermes_swarm import captain_cockpit

        home = self._study_home()
        payload = getattr(captain_cockpit, name)(home)
        if isinstance(payload, dict) and "container_running" in payload:
            return self._merge_cockpit_status(payload)
        return payload

    def _captain_mission_memory_get(self) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm.captain_memory import inspect

        query = parse_qs(urlparse(self.path).query)
        project = (query.get("project") or ["mission"])[0]
        self._json(200, inspect(self._study_home(), project))

    def _captain_cockpit_get(self, kind: str) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        try:
            home = self._study_home()
            if kind == "queue":
                from hermes_swarm.captain_cockpit import queue_view

                self._json(200, queue_view(home))
                return
            if kind == "skills":
                from hermes_swarm.captain_cockpit import list_skills

                self._json(200, list_skills(home))
                return
            if kind == "memories":
                from hermes_swarm.captain_cockpit import list_memories, read_memory

                query = parse_qs(urlparse(self.path).query)
                ident = (query.get("id") or query.get("path") or [""])[0]
                if ident:
                    self._json(200, read_memory(home, ident))
                    return
                self._json(200, list_memories(home))
                return
            if kind == "events":
                from hermes_swarm.captain_cockpit import list_events

                rows = list_events(home)
                for row in rows:
                    if not row.get("direction"):
                        inbound = str(row.get("kind") or "") in {
                            "pause",
                            "resume",
                            "stop",
                            "refresh",
                            "sync",
                            "compact",
                            "reload",
                            "model",
                            "skills-reload",
                        }
                        row["direction"] = "inbound" if inbound else "outbound"
                self._json(200, {"events": rows})
                return
            if kind == "results":
                from hermes_swarm.captain_supervisor import results_today

                query = parse_qs(urlparse(self.path).query)
                scope = (query.get("scope") or ["today"])[0]
                self._json(200, results_today(home, scope=scope))
                return
            if kind == "alerts":
                from hermes_swarm.captain_supervisor import alerts_view

                self._json(200, alerts_view(home))
                return
            if kind == "handoff":
                from hermes_swarm.captain_cockpit import read_handoff

                self._json(200, read_handoff(home))
                return
            if kind == "model":
                from hermes_swarm.captain_cockpit import load_state
                from hermes_swarm.captain_supervisor import allowed_models

                state = load_state(home)
                self._json(200, {"active_model": state.get("active_model"), "models": allowed_models()})
                return
            if kind == "lane":
                from hermes_swarm.captain_cockpit import lane_log

                query = parse_qs(urlparse(self.path).query)
                lane_id = (query.get("id") or [""])[0]
                self._json(200, lane_log(home, lane_id))
                return
            if kind == "orchestration":
                from hermes_swarm.captain_cockpit import orchestration

                self._json(200, orchestration(home))
                return
            self._json(404, {"error": "not found"})
        except Exception as exc:
            self._captain_fail(exc)

    def _costs_summary(self) -> None:
        from hermes_swarm.costs import summarize

        try:
            self._json(200, summarize(self._study_home()))
        except BotUIError:
            raise
        except Exception as exc:
            self._json(400, {"error": str(exc)})

    def _costs_logs(self) -> None:
        from hermes_swarm.costs import filter_logs, logs_csv

        query = parse_qs(urlparse(self.path).query)
        try:
            payload = filter_logs(
                self._study_home(),
                start=(query.get("from") or [""])[0],
                end=(query.get("to") or [""])[0],
                source=(query.get("source") or ["all"])[0],
                agent=(query.get("agent") or [""])[0],
            )
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        fmt = ((query.get("format") or ["json"])[0] or "json").strip().lower()
        if fmt == "csv":
            body = logs_csv(payload).encode("utf-8")
            self._send(
                200,
                body,
                "text/csv; charset=utf-8",
                extra={"Content-Disposition": 'attachment; filename="herdz-costs.csv"'},
                cache="no-store",
            )
            return
        if fmt not in {"json", ""}:
            self._json(400, {"error": "format must be json or csv"})
            return
        self._json(200, payload)

    def _captain_pty(self) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm.captain_pty import (
            PtyError,
            accept_value,
            clamp_dim,
            sanitize_session,
            serve_pty,
        )

        query = parse_qs(urlparse(self.path).query)
        try:
            session = sanitize_session((query.get("session") or ["captain-main"])[0])
            cols = clamp_dim((query.get("cols") or ["80"])[0], 80, 2, 500)
            rows = clamp_dim((query.get("rows") or ["24"])[0], 24, 1, 200)
        except PtyError as exc:
            self._json(400, {"error": str(exc)})
            return
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if "websocket" not in upgrade:
            self._send(426, b"upgrade required", "text/plain", {"Upgrade": "websocket"})
            return
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if not key:
            self._send(400, b"missing websocket key", "text/plain")
            return
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_value(key))
        self.end_headers()
        self.close_connection = True
        serve_pty(self.connection, session, cols, rows)

    def _captain_delete(self, path: str) -> None:
        if not self._captain_auth():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm import captain

        try:
            parts = path.strip("/").split("/")
            if len(parts) != 4 or parts[:3] != ["api", "captain", "lanes"]:
                self._json(404, {"error": "not found"})
                return
            self._json(200, captain.stop_lane(parts[3]))
        except Exception as exc:
            self._captain_fail(exc)

    def _panel_or_bearer(self) -> bool:
        try:
            self._user()
        except BotUIError:
            return self._bearer_matches("HERDZ_ASK_TOKEN")
        return True

    def _ask(self) -> None:
        if not self._panel_or_bearer():
            self._json(401, {"error": "sign in required"})
            return
        from hermes_swarm.ask import perform_ask

        body = self._read_json()
        agent_id = str(body.get("agent") or body.get("profile") or "").strip()
        if agent_id in {"", "default"}:
            agent_id = "general"
        if agent_id == "captain-first-mate":
            raise BotUIError("agent is not available")
        if agent_id not in self.directory.agents:
            raise BotUIError("unknown agent")
        home = getattr(self, "hermes_home", None)
        peer = body.get("peer_chars", 1500)
        try:
            peer_chars = int(peer)
        except (TypeError, ValueError):
            peer_chars = 1500
        record = body.get("record", True)
        history = body.get("history", True)
        if isinstance(record, str):
            record = record.strip().lower() not in {"0", "false", "no"}
        if isinstance(history, str):
            history = history.strip().lower() not in {"0", "false", "no"}
        payload = perform_ask(
            self.directory,
            home,
            self.directory.agents[agent_id],
            str(body.get("message") or ""),
            api_base=self.api_base,
            api_key=self.api_key,
            opener=getattr(self, "urlopen", urllib.request.urlopen),
            model=str(body.get("model") or "").strip(),
            idempotency_key=str(body.get("idempotency_key") or ""),
            record=bool(record),
            include_history=bool(history),
            peer_chars=peer_chars,
        )
        self._json(200, payload)

    def _transcribe(self) -> None:
        from hermes_swarm.transcribe import MAX_AUDIO_BYTES, TranscribeError, audio_from_multipart, transcribe_audio

        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_AUDIO_BYTES + 8192:
            raise BotUIError("audio is too large")
        try:
            filename, audio = audio_from_multipart(self.headers.get("Content-Type") or "", self.rfile.read(length))
        except TranscribeError as exc:
            raise BotUIError(str(exc)) from exc
        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        opener = getattr(self, "urlopen", urllib.request.urlopen)
        try:
            text = transcribe_audio(
                audio,
                filename,
                api_key=read_named_secret("GROQ_API_KEY", home),
                opener=opener,
                model=read_named_secret("GROQ_STT_MODEL", home),
            )
        except TranscribeError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, {"text": text})

    def _persist_turn(self, home: Path | None, api_profile: str, session_id: str, agent: Agent, message: str, reply: str) -> None:
        if home is None:
            return
        from hermes_swarm.hermes_transcript import append_turn, bind_thread, db_for_profile

        db = db_for_profile(home, api_profile)
        bind_thread(db, session_id, agent.id, self.directory.chat_id, agent.topic_id)
        append_turn(db, session_id, message, reply)

    def _connections_view(self) -> dict:
        payload = self._catalog().public()
        google_ready = self._google_client_path().is_file()
        telegram_path = self._telegram_secret_path()
        telegram_ready = all(secret_from_env_file(name, telegram_path) for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_PHONE"))
        payload["google_client"] = "client configured" if google_ready else ""
        payload["telegram_secrets"] = "configured" if telegram_ready else ""
        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        if home is not None:
            from hermes_swarm.model_catalog import catalog_view

            listed = catalog_view(home)
            payload["model_providers"] = [
                {"id": item["id"], "label": item["label"], "status": item["status"], "kind": item["kind"]}
                for item in listed["providers"]
                if item.get("kind") != "media" or item.get("connected")
            ]
        payload["gmail"] = self._gmail_status()
        payload["drive"] = self._drive_status()
        payload["github"] = self._github_public()
        for item in payload["connections"]:
            if google_ready and item.get("provider") == "google" and item.get("id") != "gmail":
                item["missing"] = [name for name in item.get("missing") or [] if not str(name).startswith("GOOGLE_")]
                if item.get("status") == "needs_secret" and not item["missing"]:
                    item["status"] = "saved" if item.get("enabled") else "disabled"
            if telegram_ready and item.get("provider") == "telegram":
                item["missing"] = [name for name in item.get("missing") or [] if not str(name).startswith("TELEGRAM_")]
                if item.get("status") == "needs_secret" and not item["missing"]:
                    item["status"] = "needs_login"
        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        from hermes_swarm.profile_grants import restart_view

        payload.update(restart_view(Path(home) if home is not None else None))
        return payload

    def _github_public(self) -> dict:
        from hermes_swarm.github_connect import status

        home = self._home()
        try:
            return status(home, pat=self._value("GITHUB_PAT"))
        except Exception:
            return {"connected": False, "state": "disconnected", "login": "", "orgs": [], "org_count": 0}

    def _github_status(self) -> None:
        self._json(200, self._github_public())

    def _github_device_payload(self) -> dict:
        from hermes_swarm.github_connect import start_device_flow

        return start_device_flow(self._home(), opener=getattr(self, "urlopen", None))

    def _github_device_start(self) -> None:
        self._json(200, self._github_device_payload())

    def _github_device_poll(self) -> None:
        from hermes_swarm.github_connect import poll_device_flow

        self._json(200, poll_device_flow(self._home(), opener=getattr(self, "urlopen", None), pat=self._value("GITHUB_PAT")))

    def _github_use_pat(self) -> None:
        from hermes_swarm.github_connect import apply_pat

        self._json(200, apply_pat(self._home(), self._value("GITHUB_PAT"), opener=getattr(self, "urlopen", None)))

    def _github_disconnect(self) -> None:
        from hermes_swarm.github_connect import disconnect

        self._json(200, disconnect(self._home()))

    def _github_author(self) -> None:
        from hermes_swarm.github_connect import save_author

        self._json(200, save_author(self._home(), self._read_json()))

    def _save_google_client(self) -> None:
        from hermes_swarm.google_connect import save_google_client

        body = self._read_json()
        raw = body.get("client")
        if not isinstance(raw, str) or not raw.strip():
            raise ConnectionError("google oauth client is not configured")
        save_google_client(self._google_client_path(), raw)
        self._json(200, {"ok": True, "status": "client configured"})

    def _save_telegram_secrets(self) -> None:
        from hermes_swarm.telegram_login import save_telegram_credentials

        body = self._read_json()
        save_telegram_credentials(
            self._telegram_secret_path(),
            str(body.get("api_id") or ""),
            str(body.get("api_hash") or ""),
            str(body.get("phone") or ""),
        )
        self._json(200, {"ok": True})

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
                self._apply_connection_grant(conn)
            elif action == "disable":
                conn = catalog.set_enabled(ident, False)
                self._apply_connection_grant(conn)
            elif action == "agents":
                agents = [str(agent) for agent in list(body.get("agents") or [])]
                if ident == "gmail":
                    from hermes_swarm.hermes_skills import is_captain

                    if any(is_captain(agent) for agent in agents):
                        raise ConnectionError("captain profiles do not receive Gmail")
                conn = catalog.set_agents(ident, agents)
                self._apply_connection_grant(conn)
            elif action == "connect":
                if ident == "drive":
                    fields = self._grant_fields(body)
                    self._json(
                        200,
                        {
                            "authorize_url": self._drive_authorize(
                                grant_agent=str(fields.get("grant_agent") or ""),
                                grant_only=bool(fields.get("grant_only")),
                                return_to=fields.get("return_to") if isinstance(fields.get("return_to"), dict) else None,
                                add_account=bool(body.get("add_account")),
                            )
                        },
                    )
                    return True
                if ident == "gmail":
                    agent = str(body.get("agent") or "")
                    only = bool(body.get("only"))
                    self._json(
                        200,
                        {
                            "authorize_url": self._gmail_authorize(
                                grant_agent=agent,
                                grant_only=only,
                                return_to=self._clean_return(body),
                                add_account=bool(body.get("add_account")),
                            )
                        },
                    )
                    return True
                self._connect(ident, body)
                return True
            elif action == "disconnect" and ident == "gmail":
                self._disconnect_gmail()
                return True
            elif action == "telegram" and ident == "gmail":
                self._gmail_telegram_link()
                return True
            elif action == "login":
                self._telegram_code(ident, body)
                return True
            elif action == "google":
                self._google_paste(ident, body)
                return True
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

    def _value(self, name: str) -> str:
        reader = getattr(self, "secret_values", None)
        if reader is not None:
            return str(reader(name) or "").strip()
        home = self._home()
        from_panel = secret_from_env_file(name, home / "secrets" / "telegram-user.env")
        if from_panel:
            return from_panel
        found = os.environ.get(name, "").strip()
        if found:
            return found
        return secret_from_env_file(name, home / ".env")

    def _home(self) -> Path:
        home = getattr(self, "hermes_home", None)
        return Path(home) if home is not None else Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))

    def _google_client_path(self) -> Path:
        override = os.environ.get("HERMES_SWARM_GOOGLE_CLIENT", "").strip()
        if override:
            return Path(override)
        from hermes_swarm.google_connect import client_file

        return client_file(self._home())

    def _telegram_secret_path(self) -> Path:
        return self._home() / "secrets" / "telegram-user.env"

    def _tokens(self):
        path = getattr(self, "token_store", None)
        if path is None:
            raise BotUIError("connection token store is not configured")
        from hermes_swarm.oauth_dcr import TokenStore

        return TokenStore(Path(path))

    def _connect(self, ident: str, body: dict) -> None:
        from hermes_swarm.connections import ConnectionError
        from hermes_swarm.google_connect import authorize_url
        from hermes_swarm.oauth_dcr import discover_oauth, pkce_pair

        conn = self._catalog()._get(ident)
        if conn.blocked:
            raise ConnectionError(conn.note or "this preset stays off")
        if conn.provider == "google":
            from hermes_swarm.google_connect import load_google_client

            client_id, client_secret = load_google_client(self._google_client_path(), self._value)
            if not client_id or not client_secret:
                raise ConnectionError("missing GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET")
            verifier, challenge = pkce_pair()
            state = os.urandom(12).hex()
            url = authorize_url(client_id, conn.app_slug, state, challenge)
            if client_secret in url:
                raise ConnectionError("google oauth client is not configured")
            pending = {"verifier": verifier, "connection": conn.id, "client_id": client_id}
            pending.update(self._grant_fields(body))
            self._tokens().put("google:" + state, pending)
            from hermes_swarm.google_connect import GOOGLE_REDIRECT

            self._json(200, {"authorize_url": url, "desktop": True, "redirect_uri": GOOGLE_REDIRECT})
            return
        if conn.provider == "github":
            started = self._github_device_payload()
            self._json(200, started)
            return
        if conn.provider == "telegram":
            from hermes_swarm.telegram_login import begin_telegram_login

            begin_telegram_login(
                self._value("TELEGRAM_API_ID"),
                self._value("TELEGRAM_API_HASH"),
                self._value("TELEGRAM_PHONE"),
                self._tokens(),
            )
            self._json(200, {"login": True})
            return
        if conn.provider == "dcr":
            opener = getattr(self, "urlopen", urllib.request.urlopen)
            server = discover_oauth(conn.target, opener)
            if server is None:
                self._json(200, {"bearer": True})
                return
            verifier, challenge = pkce_pair()
            state = os.urandom(12).hex()
            from hermes_swarm.oauth_dcr import authorization_url, register_client

            from hermes_swarm.public_origin import oauth_redirect

            if conn.id in {"notion", "linear", "cloudflare", "vercel", "figma", "supabase", "stripe"}:
                base = os.environ.get("HERMES_SWARM_MCP_CALLBACK_BASE", "https://herdz.diogolean.com").rstrip("/")
                redirect = f"{base}/oauth/mcp/{conn.id}/callback"
            else:
                redirect = oauth_redirect(self.headers, os.environ.get("HERMES_SWARM_OAUTH_REDIRECT", ""))
            client_id = register_client(server, redirect, opener)
            url = authorization_url(server, client_id, redirect, state, challenge)
            record = {
                "verifier": verifier,
                "connection": conn.id,
                "client_id": client_id,
                "token_endpoint": server.token_endpoint,
                "resource": server.resource,
                "redirect_uri": redirect,
            }
            record.update(self._grant_fields(body))
            self._tokens().put("dcr:" + state, record)
            self._json(200, {"authorize_url": url})
            return
        raise ConnectionError("this connection has no connect flow")

    def _finish_google(self, code: str, state: str) -> bool:
        from hermes_swarm.google_connect import exchange_code

        pending = self._tokens().get("google:" + state) or {}
        client_id = str(pending.get("client_id") or "")
        verifier = str(pending.get("verifier") or "")
        from hermes_swarm.google_connect import load_google_client

        file_id, file_secret = load_google_client(self._google_client_path(), lambda _name: "")
        secret = file_secret or self._value("GOOGLE_OAUTH_CLIENT_SECRET")
        if file_id and client_id and file_id != client_id:
            raise ConnectionError("google oauth failed")
        connection = str(pending.get("connection") or "")
        tokens = exchange_code(client_id, secret, code, verifier, getattr(self, "urlopen", urllib.request.urlopen))
        if connection:
            self._tokens().put("account:" + connection, tokens)
            self._finish_exclusive_grant(connection, pending)
        home = getattr(self, "hermes_home", None)
        if home is not None:
            from hermes_swarm.gmail_connect import remove_plaintext_google_token

            remove_plaintext_google_token(Path(home))
        return True

    def _google_callback(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        page = "Could not finish Google sign-in. Nothing from this address was shown."
        try:
            self._finish_google(code, state)
            page = "Google connected. You can close this page."
        except Exception:
            page = "Could not finish Google sign-in. Nothing from this address was shown."
        if code and code in page:
            page = "Could not finish Google sign-in."
        if secret_text := self._value("GOOGLE_OAUTH_CLIENT_SECRET"):
            page = page.replace(secret_text, "")
        try:
            from hermes_swarm.google_connect import load_google_client

            _, file_secret = load_google_client(self._google_client_path(), lambda _name: "")
        except Exception:
            file_secret = ""
        if file_secret:
            page = page.replace(file_secret, "")
        self._send(200, f"<p>{page}</p>".encode(), "text/html; charset=utf-8")

    def _google_paste(self, ident: str, body: dict) -> None:
        from hermes_swarm.connections import ConnectionError
        from hermes_swarm.google_connect import loopback_grant

        conn = self._catalog()._get(ident)
        if conn.provider != "google":
            raise ConnectionError("google oauth failed")
        code, state = loopback_grant(str(body.get("redirect") or ""))
        try:
            self._finish_google(code, state)
        except ConnectionError:
            raise
        except Exception as exc:
            raise ConnectionError("google oauth failed") from exc
        self._json(200, {"ok": True})

    def _telegram_code(self, ident: str, body: dict) -> None:
        from hermes_swarm.connections import ConnectionError
        from hermes_swarm.telegram_login import finish_telegram_login

        if ident != "telegram-user" or "session" in body:
            raise ConnectionError("send the login code, not the session")
        path = getattr(self, "telegram_session_path", None)
        writer = getattr(self, "login_writer", None)
        if path is None:
            raise ConnectionError("telegram login failed")
        if writer is not None:
            self._json(200, finish_telegram_login(str(body.get("code") or ""), writer, Path(path)))
            return
        from hermes_swarm.telegram_login import finish_pending_login

        self._json(
            200,
            finish_pending_login(str(body.get("code") or ""), str(body.get("password") or ""), self._tokens(), Path(path)),
        )

    def _client_key(self) -> str:
        from hermes_swarm.herdz_google import client_key

        peer = self.client_address[0] if self.client_address else ""
        return client_key(self.headers, peer)

    def _login_gate(self):
        gate = getattr(type(self), "login_gate", None)
        if gate is None:
            from hermes_swarm.herdz_google import LoginGate

            gate = LoginGate()
            type(self).login_gate = gate
        return gate

    def _redirect(self, location: str, extra: dict[str, str] | None = None) -> None:
        allowed_pages = {
            "/?login=ok",
            "/?login=failed",
            "/?login=required",
            "/?conexoes=gmail",
            "/?conexoes=gmail&gmail=failed",
            "/?conexoes=1",
            "/?conexoes=1&oauth=failed",
            "/?apps=1",
            "/?apps=1&oauth=failed",
        }
        chat_return = bool(re.fullmatch(r"/\?chat=1&agent=[a-z][a-z0-9-]{0,40}", location or ""))
        allowed = location in allowed_pages or chat_return or location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        if not allowed:
            location = "/?login=failed"
        headers = {"Location": location}
        if extra:
            headers.update(extra)
        self._send(302, b"", "text/plain", headers)

    def _gmail_account_ready(self) -> bool:
        path = getattr(self, "token_store", None)
        if path is None:
            return False
        from hermes_swarm.gmail_connect import account_is_connected

        return account_is_connected(Path(path))

    def _gmail_status(self) -> dict:
        from hermes_swarm.gmail_connect import GATEWAY_NOTE
        from hermes_swarm.gmail_mcp import publish_gmail_status

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        path = getattr(self, "token_store", None)
        pair = self._google_login_pair() or ("", "")
        opener = getattr(self, "urlopen", urllib.request.urlopen)
        if home is None:
            if path is None:
                return {"state": "disconnected", "email": "", "gateway": GATEWAY_NOTE}
            from hermes_swarm.gmail_connect import public_status

            try:
                return public_status(self._tokens(), pair[0], pair[1], opener, refresh=True)
            except Exception:
                return {"state": "disconnected", "email": "", "gateway": GATEWAY_NOTE}
        store = None
        if path is not None:
            try:
                store = self._tokens()
            except BotUIError:
                store = None
        result = publish_gmail_status(Path(home), store, pair[0], pair[1], opener)
        if store is not None:
            try:
                from hermes_swarm.gmail_connect import public_google_accounts

                fallback = []
                if self.catalog is not None and "gmail" in self.catalog.connections:
                    fallback = list(self.catalog.connections["gmail"].agents or [])
                result["accounts"] = public_google_accounts(store, "gmail", fallback_agents=fallback)
            except Exception:
                result["accounts"] = []
        else:
            result["accounts"] = []
        return result

    def _agent_status(self) -> None:
        from hermes_swarm.agent_status import summarize

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        if home is None:
            self._json(200, {"agents": {}})
            return
        ids = [agent.id for agent in self.directory.agents.values() if not agent.archived]
        self._json(200, {"agents": summarize(Path(home), ids, self._pending_approvals())})

    def _clear_restart(self) -> None:
        from hermes_swarm.profile_grants import clear_restart

        home = getattr(self, "hermes_home", None) or getattr(self.directory, "hermes_home", None)
        if home is not None:
            clear_restart(Path(home))

    def _clean_return(self, body: dict) -> dict:
        from hermes_swarm.gmail_connect import clean_return
        from hermes_swarm.hermes_skills import is_captain

        raw = (body or {}).get("return_to")
        if not isinstance(raw, dict):
            raw = {"agent": (body or {}).get("agent") or "", "session": (body or {}).get("session") or ""}
        back = clean_return(raw)
        agent = str(back.get("agent") or "")
        if agent and (is_captain(agent) or agent not in self.directory.agents):
            back["agent"] = ""
        if not back.get("agent") and not back.get("session"):
            return {}
        return back

    def _chat_return(self, back: dict) -> str:
        agent = str((back or {}).get("agent") or "")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", agent) or agent not in self.directory.agents:
            return ""
        return f"/?chat=1&agent={agent}"

    def _post_session_note(self, agent_id: str, session_id: str, text: str) -> None:
        from hermes_swarm.hermes_transcript import append_turn, db_for_profile, resolve_chat_target

        if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", agent_id or ""):
            return
        agent = self.directory.agents.get(agent_id)
        if agent is None:
            return
        home = self._home()
        profile, resolved = resolve_chat_target(home, agent)
        session = session_id if re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", session_id or "") else resolved
        append_turn(
            db_for_profile(home, profile),
            session,
            "",
            text,
            home=home,
            agent_id=agent.id,
            platform_message_id=f"herdz-connect-note:{agent_id}:{text[:80]}",
            profile_name="" if profile == "default" else profile,
        )

    def _grant_fields(self, body: dict) -> dict[str, object]:
        from hermes_swarm.hermes_skills import is_captain

        fields: dict[str, object] = {}
        back = self._clean_return(body or {})
        if back:
            fields["return_to"] = back
        agent = str((body or {}).get("agent") or (back.get("agent") if back else "") or "").strip()
        if not agent or is_captain(agent) or agent not in self.directory.agents:
            return fields
        fields["grant_agent"] = agent
        fields["grant_only"] = bool((body or {}).get("only"))
        return fields

    def _finish_exclusive_grant(self, connection_id: str, pending: dict) -> None:
        from hermes_swarm.hermes_skills import is_captain

        agent = str((pending or {}).get("grant_agent") or "").strip()
        if not agent or is_captain(agent):
            return
        catalog = self._catalog()
        if connection_id not in catalog.connections:
            try:
                catalog.add_preset(connection_id)
            except Exception:
                return
        current = catalog._get(connection_id)
        agents = [item for item in current.agents if not is_captain(item)]
        if agent not in agents:
            agents.append(agent)
        conn = catalog.set_agents(connection_id, agents)
        if not conn.enabled:
            try:
                conn = catalog.set_enabled(connection_id, True)
            except ConnectionError:
                conn = catalog._get(connection_id)
        self._apply_connection_grant(conn)

    def _apply_connection_grant(self, conn) -> None:
        """Push the agent list into profile config. Captains are never included."""
        from hermes_swarm.hermes_skills import is_captain
        from hermes_swarm.profile_grants import mark_restart

        home = self._home()
        agents = [agent for agent in conn.agents if not is_captain(agent)]
        changed = False
        if conn.id == "gmail":
            from hermes_swarm.gmail_mcp import sync_gmail_profiles

            if self._gmail_account_ready() or not conn.enabled:
                before = _profile_snapshot(home)
                sync_gmail_profiles(home, agents if conn.enabled else [])
                changed = _profile_snapshot(home) != before
        else:
            from hermes_swarm.profile_grants import sync_connection

            changed = sync_connection(home, conn)
        if changed:
            mark_restart(home)

    def _drive_authorize(self, grant_agent: str = "", grant_only: bool = False, return_to: dict | None = None, add_account: bool = False) -> str:
        """Google consent URL for Drive uploads, using the panel Google sign-in web client."""
        import secrets as _secrets
        from urllib.parse import urlencode

        from hermes_swarm.gmail_connect import _allowed_redirect
        from hermes_swarm.herdz_google import HerdzLoginError, login_redirect_uri
        from hermes_swarm.hermes_skills import is_captain
        from hermes_swarm.oauth_dcr import pkce_pair

        pair = self._google_login_pair()
        if pair is None:
            raise ConnectionError("Google Drive needs the panel Google sign-in client")
        try:
            redirect_uri = login_redirect_uri(self.headers)
        except HerdzLoginError:
            raise ConnectionError("Google Drive connect failed") from None
        if not redirect_uri or not _allowed_redirect(redirect_uri):
            raise ConnectionError("Google Drive connect failed")
        verifier, challenge = pkce_pair()
        state = "hd_" + _secrets.token_hex(12)
        store = self._tokens()
        store.delete_prefix("drive:pending:")
        agent = grant_agent.strip()
        if agent and (is_captain(agent) or agent not in self.directory.agents):
            agent = ""
        pending_row: dict[str, object] = {
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "created_at": int(time.time()),
        }
        if agent:
            pending_row["grant_agent"] = agent
            pending_row["grant_only"] = bool(grant_only)
        if isinstance(return_to, dict) and return_to:
            pending_row["return_to"] = return_to
        store.put("drive:pending:" + state, pending_row)
        query = urlencode(
            {
                "client_id": pair[0],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid email https://www.googleapis.com/auth/drive.file",
                "access_type": "offline",
                "prompt": "select_account consent" if add_account else "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return "https://accounts.google.com/o/oauth2/v2/auth?" + query

    def _drive_browser_start(self) -> None:
        try:
            self._user()
        except BotUIError:
            self._redirect("/?login=required")
            return
        try:
            self._redirect(self._drive_authorize())
        except Exception:
            self._redirect("/?apps=1&oauth=failed")

    def _drive_browser_finish(self) -> None:
        from urllib.parse import urlencode
        from urllib.request import Request

        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        fail = "/?apps=1&oauth=failed"
        if (query.get("error") or [""])[0] or not state.startswith("hd_") or not code:
            self._redirect(fail)
            return
        pair = self._google_login_pair()
        if pair is None:
            self._redirect(fail)
            return
        store = self._tokens()
        pending = store.get("drive:pending:" + state) or {}
        store.delete("drive:pending:" + state)
        if not pending or time.time() - int(pending.get("created_at") or 0) > 900:
            self._redirect(fail)
            return
        try:
            from hermes_swarm.herdz_google import login_redirect_uri

            if login_redirect_uri(self.headers) != pending.get("redirect_uri"):
                self._redirect(fail)
                return
            req = Request(
                "https://oauth2.googleapis.com/token",
                data=urlencode(
                    {
                        "code": code,
                        "client_id": pair[0],
                        "client_secret": pair[1],
                        "redirect_uri": pending["redirect_uri"],
                        "grant_type": "authorization_code",
                        "code_verifier": pending["verifier"],
                    }
                ).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            opener = getattr(self, "urlopen", urllib.request.urlopen)
            with opener(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            access = str(payload.get("access_token") or "")
            refresh = str(payload.get("refresh_token") or "")
            scope = str(payload.get("scope") or "")
            if not access or "drive" not in scope:
                self._redirect(fail)
                return
            email = ""
            try:
                info = Request("https://openidconnect.googleapis.com/v1/userinfo", headers={"Authorization": "Bearer " + access})
                with opener(info, timeout=15) as resp:
                    email = str(json.loads(resp.read().decode("utf-8", "replace")).get("email") or "")
            except Exception:
                email = ""
            from hermes_swarm.gmail_connect import upsert_google_account

            fallback_agents = []
            if self.catalog is not None and "drive" in self.catalog.connections:
                fallback_agents = list(self.catalog.connections["drive"].agents or [])
            upsert_google_account(
                store,
                "drive",
                {
                    "access_token": access,
                    "refresh_token": refresh,
                    "expires_at": int(time.time()) + int(payload.get("expires_in") or 3600),
                    "scope": scope,
                    "email": email,
                },
                grant_agent=str(pending.get("grant_agent") or "").strip(),
                fallback_agents=fallback_agents,
            )
            self._finish_exclusive_grant("drive", pending)
        except Exception:
            self._redirect(fail)
            return
        back = pending.get("return_to") if isinstance(pending.get("return_to"), dict) else None
        self._redirect("/?apps=1")

    def _drive_status(self) -> dict:
        try:
            from hermes_swarm.gmail_connect import public_google_accounts

            fallback = []
            if self.catalog is not None and "drive" in self.catalog.connections:
                fallback = list(self.catalog.connections["drive"].agents or [])
            accounts = public_google_accounts(self._tokens(), "drive", fallback_agents=fallback)
        except Exception:
            accounts = []
        primary = next((a for a in accounts if a.get("state") == "connected" and a.get("is_default")), None) or next(
            (a for a in accounts if a.get("state") == "connected"), None
        )
        if primary is not None:
            return {"state": "connected", "email": str(primary.get("email") or ""), "accounts": accounts}
        return {"state": "disconnected", "email": "", "accounts": accounts}

    def _google_account_grant(self) -> None:
        from hermes_swarm.gmail_connect import set_google_account_agent
        from hermes_swarm.hermes_skills import is_captain

        body = self._read_json()
        service = str(body.get("service") or "").strip().lower()
        account_id = str(body.get("account_id") or "").strip().lower()
        agent = str(body.get("agent") or "").strip()
        enabled = bool(body.get("enabled"))
        if service not in {"gmail", "drive"} or not account_id or not agent:
            raise BotUIError("service, account_id, and agent are required")
        if service == "gmail" and is_captain(agent):
            raise ConnectionError("captain profiles do not receive Gmail")
        catalog = self._catalog()
        if service not in catalog.connections:
            catalog.add_preset(service)
        fallback = list(catalog.connections[service].agents or [])
        _, union_agents = set_google_account_agent(
            self._tokens(),
            service,
            account_id,
            agent,
            enabled,
            fallback_agents=fallback,
        )
        conn = catalog.set_agents(service, union_agents)
        if union_agents and not conn.enabled:
            conn = catalog.set_enabled(service, True)
        self._apply_connection_grant(conn)
        self._json(200, {"ok": True, "gmail": self._gmail_status(), "drive": self._drive_status()})

    def _google_account_disconnect(self) -> None:
        from hermes_swarm.gmail_connect import disconnect_google_account

        body = self._read_json()
        service = str(body.get("service") or "").strip().lower()
        account_id = str(body.get("account_id") or "").strip().lower()
        if service not in {"gmail", "drive"} or not account_id:
            raise BotUIError("service and account_id are required")
        catalog = self._catalog()
        fallback = list(catalog.connections[service].agents or []) if service in catalog.connections else []
        bundle, union_agents = disconnect_google_account(
            self._tokens(),
            service,
            account_id,
            getattr(self, "urlopen", urllib.request.urlopen),
            fallback_agents=fallback,
        )
        if service in catalog.connections:
            conn = catalog.set_agents(service, union_agents)
            if not bundle.get("items"):
                conn = catalog.set_enabled(service, False)
            self._apply_connection_grant(conn)
        self._json(200, {"ok": True, "gmail": self._gmail_status(), "drive": self._drive_status()})

    def _gmail_authorize(self, grant_agent: str = "", grant_only: bool = False, return_to: dict | None = None, add_account: bool = False) -> str:
        from hermes_swarm.gmail_connect import begin_gmail
        from hermes_swarm.herdz_google import HerdzLoginError, login_redirect_uri

        pair = self._google_login_pair()
        if pair is None:
            raise ConnectionError("Gmail uses the panel Google sign-in client")
        catalog = self._catalog()
        if "gmail" not in catalog.connections:
            catalog.add_preset("gmail")
        try:
            redirect_uri = login_redirect_uri(self.headers)
        except HerdzLoginError as exc:
            raise ConnectionError("Gmail connect failed") from exc
        if not redirect_uri:
            raise ConnectionError("Gmail connect failed")
        client_id, secret = pair
        from hermes_swarm.hermes_skills import is_captain

        agent = grant_agent.strip()
        if agent and (is_captain(agent) or agent not in self.directory.agents):
            agent = ""
        url = begin_gmail(
            self._tokens(),
            client_id,
            secret,
            redirect_uri,
            grant_agent=agent,
            grant_only=bool(grant_only and agent),
            return_to=return_to,
            add_account=add_account,
        )
        if secret in url:
            raise ConnectionError("Gmail connect failed")
        return url

    def _gmail_browser_start(self) -> None:
        try:
            self._user()
        except BotUIError:
            self._redirect("/?login=required")
            return
        try:
            self._redirect(self._gmail_authorize())
        except ConnectionError:
            self._redirect("/?conexoes=gmail&gmail=failed")

    def _gmail_browser_finish(self) -> None:
        from hermes_swarm.gmail_connect import finish_gmail
        from hermes_swarm.herdz_google import HerdzLoginError, login_redirect_uri

        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        if (query.get("error") or [""])[0]:
            self._redirect("/?conexoes=gmail&gmail=failed")
            return
        pair = self._google_login_pair()
        if pair is None:
            self._redirect("/?conexoes=gmail&gmail=failed")
            return
        try:
            redirect_uri = login_redirect_uri(self.headers)
        except HerdzLoginError:
            self._redirect("/?conexoes=gmail&gmail=failed")
            return
        try:
            email = finish_gmail(
                self._tokens(),
                pair[0],
                pair[1],
                code,
                state,
                redirect_uri,
                getattr(self, "urlopen", urllib.request.urlopen),
                self._home(),
            )
            self._activate_gmail()
        except Exception:
            self._redirect("/?conexoes=gmail&gmail=failed")
            return
        from hermes_swarm.gmail_connect import consume_return

        back = consume_return(self._tokens())
        if back.get("agent"):
            shown = email if email and "\n" not in email and len(email) < 200 else "your account"
            self._post_session_note(
                str(back.get("agent") or ""),
                str(back.get("session") or ""),
                f"Gmail connected ({shown}). You can ask about your email now.",
            )
        self._redirect(self._chat_return(back) or "/?conexoes=gmail")

    def _activate_gmail(self) -> None:
        from hermes_swarm.gmail_mcp import sync_gmail_profiles
        from hermes_swarm.hermes_skills import is_captain

        from hermes_swarm.gmail_connect import consume_grant
        from hermes_swarm.profile_grants import mark_restart

        catalog = self._catalog()
        if "gmail" not in catalog.connections:
            catalog.add_preset("gmail")
        conn = catalog._get("gmail")
        grant, only = consume_grant(self._tokens())
        if grant and not is_captain(grant) and grant in self.directory.agents and only:
            agents = [grant]
        else:
            agents = [agent for agent in conn.agents if not is_captain(agent)]
            if grant and not is_captain(grant) and grant in self.directory.agents and grant not in agents:
                agents.append(grant)
            if not agents:
                agents = ["general"]
        conn.enabled = True
        conn.agents = agents
        catalog.save()
        home = self._home()
        before = _profile_snapshot(home)
        sync_gmail_profiles(home, agents)
        if _profile_snapshot(home) != before:
            mark_restart(home)
        self._probe_gmail_tools(home)

    def _probe_gmail_tools(self, home: Path) -> None:
        del home
        self._gmail_status()

    def _disconnect_gmail(self) -> None:
        from hermes_swarm.gmail_connect import disconnect_gmail

        home = self._home()
        disconnect_gmail(self._tokens(), getattr(self, "urlopen", urllib.request.urlopen), home)
        catalog = self._catalog()
        if "gmail" in catalog.connections:
            conn = catalog._get("gmail")
            conn.enabled = False
            catalog.save()
        from hermes_swarm.gmail_connect import write_gmail_public

        try:
            write_gmail_public(home, {"state": "disconnected", "email": "", "tools": ""})
        except OSError:
            pass
        self._json(200, {"ok": True, "gmail": self._gmail_status()})

    def _gmail_owner_id(self) -> str:
        from hermes_swarm.bot_host import read_env_file

        env_path = Path(os.environ.get("HERMES_SWARM_TELEGRAM_ENV", str(self._home() / "secrets" / "telegram.env")))
        raw = read_env_file(env_path).get("TELEGRAM_ALLOWED_USER_IDS", "")
        ids = [part.strip() for part in raw.split(",") if part.strip()]
        if len(ids) != 1 or not ids[0].isdigit():
            raise ConnectionError("telegram owner is not configured")
        return ids[0]

    def _gmail_telegram_link(self) -> None:
        from hermes_swarm.gmail_connect import send_telegram_button

        token, _chat = _telegram_target(self._home())
        send_telegram_button(token, self._gmail_owner_id(), getattr(self, "urlopen", urllib.request.urlopen))
        self._json(200, {"ok": True})

    def _dcr_callback(self) -> None:
        from hermes_swarm.oauth_dcr import AuthServer, exchange_code
        from hermes_swarm.public_origin import oauth_redirect

        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        failed = "/?conexoes=1&oauth=failed"
        if (query.get("error") or [""])[0] or not code or not state or len(state) > 80 or any(char in state + code for char in "\r\n"):
            self._redirect(failed)
            return
        try:
            pending = self._tokens().get("dcr:" + state) or {}
            self._tokens().delete("dcr:" + state)
            redirect = str(pending.get("redirect_uri") or "")
            current = oauth_redirect(self.headers, os.environ.get("HERMES_SWARM_OAUTH_REDIRECT", ""))
            token_endpoint = str(pending.get("token_endpoint") or "")
            client_id = str(pending.get("client_id") or "")
            verifier = str(pending.get("verifier") or "")
            connection = str(pending.get("connection") or "")
            if not pending or redirect != current or not token_endpoint.startswith("https://") or not client_id or not verifier:
                raise ConnectionError("oauth failed")
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", connection):
                raise ConnectionError("oauth failed")
            server = AuthServer(
                authorization_endpoint="https://oauth.invalid/authorize",
                token_endpoint=token_endpoint,
                registration_endpoint="",
                resource=str(pending.get("resource") or ""),
                scopes=(),
            )
            tokens = exchange_code(
                server,
                client_id,
                redirect,
                code,
                verifier,
                getattr(self, "urlopen", urllib.request.urlopen),
            )
            self._tokens().put("account:" + connection, tokens)
            self._finish_exclusive_grant(connection, pending)
        except Exception:
            self._redirect(failed)
            return
        if code and code in "/?conexoes=1":
            self._redirect(failed)
            return
        back = pending.get("return_to") if isinstance(pending.get("return_to"), dict) else {}
        label = connection[:1].upper() + connection[1:] if connection else "Account"
        if back.get("agent"):
            self._post_session_note(
                str(back.get("agent") or ""),
                str(back.get("session") or ""),
                f"{label} connected. You can ask about it now.",
            )
        self._redirect(self._chat_return(back) or "/?conexoes=1")

    def _mcp_oauth_callback(self, server_id: str) -> None:
        from hermes_swarm.oauth_dcr import AuthServer, exchange_code

        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        failed = "/?apps=1&oauth=failed"
        official = {"notion", "linear", "cloudflare", "vercel", "figma", "supabase", "stripe"}
        base = os.environ.get("HERMES_SWARM_MCP_CALLBACK_BASE", "https://herdz.diogolean.com").rstrip("/")
        expected = f"{base}/oauth/mcp/{server_id}/callback"
        if server_id not in official or (query.get("error") or [""])[0] or not code or not state:
            self._redirect(failed)
            return
        try:
            pending = self._tokens().get("dcr:" + state) or {}
            self._tokens().delete("dcr:" + state)
            redirect = str(pending.get("redirect_uri") or "")
            connection = str(pending.get("connection") or "")
            if redirect != expected or connection != server_id:
                raise ConnectionError("oauth failed")
            token_endpoint = str(pending.get("token_endpoint") or "")
            client_id = str(pending.get("client_id") or "")
            verifier = str(pending.get("verifier") or "")
            if not token_endpoint.startswith("https://") or not client_id or not verifier:
                raise ConnectionError("oauth failed")
            server = AuthServer(
                authorization_endpoint="https://oauth.invalid/authorize",
                token_endpoint=token_endpoint,
                registration_endpoint="",
                resource=str(pending.get("resource") or ""),
                scopes=(),
            )
            tokens = exchange_code(server, client_id, redirect, code, verifier, getattr(self, "urlopen", urllib.request.urlopen))
            self._tokens().put("account:" + connection, tokens)
            self._finish_exclusive_grant(connection, pending)
        except Exception:
            self._redirect(failed)
            return
        back = pending.get("return_to") if isinstance(pending.get("return_to"), dict) else {}
        label = connection[:1].upper() + connection[1:] if connection else "Account"
        if back.get("agent"):
            self._post_session_note(
                str(back.get("agent") or ""),
                str(back.get("session") or ""),
                f"{label} connected. You can ask about it now.",
            )
        self._redirect(self._chat_return(back) or "/?apps=1")

    def _nous_apps(self) -> None:
        from hermes_swarm.nous_connectors import NousError, list_apps, public_apps

        home = self._home()
        try:
            apps = list_apps(home, getattr(self, "nous_runner", None))
        except NousError as exc:
            self._json(200, {"apps": [], "error": str(exc), "limitation": ""})
            return
        agent = str((parse_qs(urlparse(self.path).query).get("agent") or [self.directory.current or ""])[0])
        self._json(200, public_apps(home, agent, apps))

    def _nous_status(self) -> None:
        from hermes_swarm.nous_connectors import NousError, connect_status

        app = (parse_qs(urlparse(self.path).query).get("app") or [""])[0]
        try:
            self._json(200, connect_status(self._home(), app, getattr(self, "nous_runner", None)))
        except NousError as exc:
            raise BotUIError(str(exc)) from exc

    def _connected_note(self) -> None:
        body = self._read_json()
        service = str(body.get("service") or "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", service):
            raise BotUIError("unknown connection")
        agent = str(body.get("agent") or "").strip()
        session = str(body.get("session") or "").strip()
        label = "Gmail" if service == "gmail" else service[:1].upper() + service[1:]
        self._post_session_note(agent, session, f"{label} connected. You can ask about it now.")
        self._json(200, {"ok": True})

    def _nous_connect(self) -> None:
        from hermes_swarm.nous_connectors import NousError, begin_connect

        body = self._read_json()
        app = str(body.get("app") or "")
        try:
            from hermes_swarm.nous_connectors import run_command

            runner = getattr(self, "nous_runner", None)
            started = begin_connect(self._home(), app, None if runner in {None, run_command} else runner)
        except NousError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, started)

    def _nous_disconnect(self) -> None:
        from hermes_swarm.nous_connectors import NousError, disconnect_app

        app = str(self._read_json().get("app") or "")
        try:
            disconnect_app(self._home(), app, getattr(self, "nous_runner", None))
        except NousError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, {"ok": True})

    def _nous_grant(self) -> None:
        from hermes_swarm.hermes_skills import is_captain
        from hermes_swarm.nous_connectors import NousError, set_grant

        body = self._read_json()
        agent = str(body.get("agent") or self.directory.current or "")
        if is_captain(agent):
            raise BotUIError("captain profiles do not receive connectors")
        try:
            set_grant(self._home(), str(body.get("app") or ""), agent, bool(body.get("enabled")))
        except NousError as exc:
            raise BotUIError(str(exc)) from exc
        self._json(200, {"ok": True})

    def _google_login_pair(self) -> tuple[str, str] | None:
        from hermes_swarm.herdz_google import client_pair

        return client_pair(self._value("HERDZ_GOOGLE_CLIENT_ID"), self._value("HERDZ_GOOGLE_CLIENT_SECRET"))

    def _herdz_google_start(self) -> None:
        from hermes_swarm.herdz_google import HerdzLoginError, authorize_url, login_redirect_uri

        pair = self._google_login_pair()
        if pair is None:
            self._send(404, b"not found", "text/plain")
            return
        gate = self._login_gate()
        if not gate.allowed(self._client_key()):
            self._redirect("/?login=failed")
            return
        try:
            redirect_uri = login_redirect_uri(self.headers)
        except HerdzLoginError:
            self._redirect("/?login=failed")
            return
        started = gate.begin(redirect_uri)
        if started is None:
            self._redirect("/?login=failed")
            return
        client_id, secret = pair
        url = authorize_url(client_id, redirect_uri, started["state"], started["nonce"], started["challenge"])
        if secret in url:
            gate.pop(started["state"])
            self._redirect("/?login=failed")
            return
        self._redirect(url)

    def _herdz_google_finish(self) -> None:
        from hermes_swarm.herdz_google import HerdzLoginError, exchange_code, login_redirect_uri, verify_id_token
        from hermes_swarm.public_origin import request_is_https, session_cookie

        query = parse_qs(urlparse(self.path).query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        gate = self._login_gate()
        key = self._client_key()
        if not gate.allowed(key) or (query.get("error") or [""])[0]:
            gate.pop(state)
            gate.fail(key)
            self._redirect("/?login=failed")
            return
        pending = gate.pop(state)
        pair = self._google_login_pair()
        if pending is None or not code or pair is None:
            gate.fail(key)
            self._redirect("/?login=failed")
            return
        client_id, secret = pair
        try:
            current = login_redirect_uri(self.headers)
            if current != pending["redirect_uri"]:
                raise HerdzLoginError("google sign-in failed")
            opener = getattr(self, "urlopen", urllib.request.urlopen)
            id_token = exchange_code(client_id, secret, code, pending["verifier"], pending["redirect_uri"], opener)
            email = verify_id_token(
                id_token,
                client_id=client_id,
                nonce=pending["nonce"],
                jwks=gate.certs(opener, id_token),
                allowed=self._allowed_emails(),
            )
        except HerdzLoginError:
            gate.fail(key)
            self._redirect("/?login=failed")
            return
        if secret in email:
            gate.fail(key)
            self._redirect("/?login=failed")
            return
        gate.succeed(key)
        token = sign_session(self.secret, USERNAME)
        self._redirect(
            "/?login=ok",
            {"Set-Cookie": session_cookie(token, https=request_is_https(self.headers))},
        )

    def _allowed_emails(self):
        from hermes_swarm.herdz_google import allowed_emails

        return allowed_emails(self._value("HERDZ_ALLOWED_EMAILS"))

    def _login(self) -> None:
        gate = self._login_gate()
        key = self._client_key()
        if not gate.allowed(key):
            self._json(429, {"error": "sign in failed"}, {"Retry-After": str(gate.lockout)})
            return
        body = self._read_json()
        if not check_login(str(body.get("username") or ""), str(body.get("password") or ""), self.password):
            gate.fail(key)
            self._json(401, {"error": "sign in failed"})
            return
        gate.succeed(key)
        from hermes_swarm.public_origin import request_is_https, session_cookie

        token = sign_session(self.secret, USERNAME)
        self._json(
            200,
            {"ok": True, "username": USERNAME},
            {"Set-Cookie": session_cookie(token, https=request_is_https(self.headers))},
        )

    def _guard(self, action: Callable[[], None]) -> None:
        try:
            if not getattr(self, "_study_reconciled_once", False):
                self._reconcile_study_state()
                self._study_reconciled_once = True
            self._user()
            action()
        except BotUIError as exc:
            self._json(401, {"error": str(exc)})
        except Exception as exc:
            from hermes_swarm.github_connect import GitHubConnectError

            if isinstance(exc, GitHubConnectError):
                self._json(400, self._error_payload(str(exc)))
                return
            raise

    def _asset_build(self) -> str:
        """Short hash of the shell files. It changes when the page changes."""
        digest = hashlib.sha256()
        for name in ("index.html", "app.css", "app.js", "sw.js"):
            file_path = self.web_root / name
            digest.update(file_path.read_bytes() if file_path.is_file() else b"")
        return digest.hexdigest()[:12]

    def _index_body(self) -> bytes:
        build = self._asset_build()
        text = (self.web_root / "index.html").read_text(encoding="utf-8")
        text = re.sub(r'href="/app\.css(?:\?[^"]*)?"', f'href="/app.css?v={build}"', text, count=1)
        text = re.sub(r'src="/app\.js(?:\?[^"]*)?"', f'src="/app.js?v={build}"', text, count=1)
        if 'name="swarm-build"' in text:
            text = re.sub(r'name="swarm-build" content="[^"]*"', f'name="swarm-build" content="{build}"', text, count=1)
        else:
            text = text.replace("<title>", f'<meta name="swarm-build" content="{build}">\n  <title>', 1)
        hidden = 'id="login-google" class="login-google" href="/oauth/google/start" hidden'
        if self._google_login_pair() is not None:
            text = text.replace(hidden, hidden.replace(" hidden", ""), 1)
        secret = self._value("HERDZ_GOOGLE_CLIENT_SECRET")
        if len(secret) >= 8:
            text = text.replace(secret, "")
        return text.encode("utf-8")

    def _file(self, name: str, content_type: str, cache: str = "no-store") -> None:
        path = (self.web_root / name).resolve()
        if self.web_root.resolve() not in path.parents and path != self.web_root.resolve():
            self._send(404, b"not found", "text/plain")
            return
        if not path.is_file():
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, path.read_bytes(), content_type, cache=cache)


def make_server(
    host: str,
    port: int,
    directory: AgentDirectory,
    password: str,
    secret: bytes,
    api_base: str,
    api_key: str,
    catalog: Catalog | None = None,
    hermes_home: Path | None = None,
    token_store: Path | None = None,
    telegram_session_path: Path | None = None,
    login_writer: Callable[[str], str] | None = None,
    secret_values: Callable[[str], str] | None = None,
    urlopen: Callable | None = None,
) -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise BotUIError("the bot UI binds loopback only")

    class Bound(BotHandler):
        pass

    Bound.directory = directory
    Bound.study_state = {"state": "idle"}
    Bound.password = password
    Bound.secret = secret
    Bound.api_base = api_base
    Bound.api_key = api_key
    Bound.web_root = WEB_ROOT
    Bound.catalog = catalog
    Bound.hermes_home = hermes_home
    Bound.token_store = token_store
    Bound.telegram_session_path = telegram_session_path
    Bound.login_writer = staticmethod(login_writer) if login_writer is not None else None
    Bound.secret_values = staticmethod(secret_values) if secret_values is not None else None
    if urlopen is not None:
        Bound.urlopen = staticmethod(urlopen)
    from hermes_swarm.nous_connectors import run_command

    Bound.nous_runner = staticmethod(run_command)
    from hermes_swarm.captains import CaptainHub
    from hermes_swarm.mcp_tokens import TokenStore

    state_dir = Path(hermes_home) / "swarm-bot" if hermes_home is not None else directory.session_path.parent
    state_dir.mkdir(parents=True, exist_ok=True)
    Bound.mcp_tokens = TokenStore(state_dir / "mcp-tokens.json")
    Bound.captain_hub = CaptainHub(state_dir / "captains.json")
    from hermes_swarm.herdz_google import LoginGate

    Bound.login_gate = LoginGate()
    Bound.session_revoke_path = state_dir / "session-revoked"
    if catalog is not None and token_store is not None:
        token_path = Path(token_store)

        def account_ready(ident: str, path: Path = token_path) -> bool:
            if ident != "gmail":
                return False
            from hermes_swarm.gmail_connect import account_is_connected

            return account_is_connected(path)

        catalog.account_ready = account_ready
    if hermes_home is not None and token_store is not None:
        from hermes_swarm.gmail_mcp import start_gmail_mcp
        from hermes_swarm.herdz_google import client_pair

        home_path = Path(hermes_home)
        catalog_path = catalog.path if catalog is not None else home_path / "swarm-bot" / "connections.json"

        def gmail_client_pair(reader=secret_values, home_for_env: Path = home_path):
            def value(name: str) -> str:
                if reader is not None:
                    return str(reader(name) or "").strip()
                found = os.environ.get(name, "").strip()
                if found:
                    return found
                return secret_from_env_file(name, home_for_env / ".env")

            return client_pair(value("HERDZ_GOOGLE_CLIENT_ID"), value("HERDZ_GOOGLE_CLIENT_SECRET"))

        start_gmail_mcp(
            home_path,
            Path(token_store),
            catalog_path,
            gmail_client_pair,
            urlopen or urllib.request.urlopen,
        )
    if hermes_home is not None:
        try:
            from hermes_swarm.paid_media import ensure_runtime, start_collector

            ensure_runtime(Path(hermes_home))
            start_collector(Path(hermes_home))
            from hermes_swarm.secrets_vault import apply_to_environ

            apply_to_environ(Path(hermes_home))
        except Exception:
            pass
        from hermes_swarm.gmail_mcp import publish_gmail_status
        from hermes_swarm.oauth_dcr import TokenStore as GmailTokenStore

        home_path = Path(hermes_home)
        pair = ("", "")
        if token_store is not None:
            try:
                loaded = gmail_client_pair()
            except Exception:
                loaded = None
            if isinstance(loaded, tuple) and len(loaded) == 2:
                pair = loaded
        publish_gmail_status(
            home_path,
            GmailTokenStore(Path(token_store)) if token_store is not None else None,
            pair[0],
            pair[1],
            urlopen or urllib.request.urlopen,
        )
    Bound.mcp_sessions = {}
    Bound.hub_answer = None
    server = ThreadingHTTPServer((host, port), Bound)
    server.daemon_threads = True
    return server


def gateway_reply(request: urllib.request.Request, opener, api_key: str) -> tuple[str, str, dict[str, str]]:
    """Call the gateway twice when the first attempt does not return text."""
    failure = "error"
    retries = 0
    http_503 = 0
    empty = {"provider": "", "model": "", "source": ""}

    def finish(payload: dict[str, str]) -> dict[str, str]:
        payload["retries"] = str(retries)
        payload["http_503"] = str(http_503)
        return payload

    for attempt in (1, 2):
        try:
            with opener(request, timeout=180) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = _http_error_detail(exc, api_key)
            failure = format_gateway_failure(f"http {exc.code}", detail)
            print(f"panel chat gateway {failure}", file=sys.stderr)
            if exc.code == 503:
                http_503 += 1
            if attempt == 1 and exc.code in {409, 429, 502, 503, 504}:
                retries += 1
                continue
            return "", failure, finish(empty)
        except TimeoutError:
            failure = "Timeout after 180s"
            print(f"panel chat {failure}", file=sys.stderr)
            if attempt == 1:
                retries += 1
                continue
            return "", failure, finish(empty)
        except Exception as exc:
            failure = type(exc).__name__
            if "timed out" in str(exc).lower():
                failure = "Timeout after 180s"
            print(f"panel chat {failure}", file=sys.stderr)
            if attempt == 1:
                retries += 1
                continue
            return "", failure, finish(empty)
        if api_key and api_key in raw:
            raw = raw.replace(api_key, "")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {}
        runtime = response_runtime(payload if isinstance(payload, dict) else {})
        reply = completion_text(raw)
        if reply:
            print(
                f"panel chat served provider={runtime.get('provider') or '-'} model={runtime.get('model') or '-'} source={runtime.get('source') or '-'}",
                file=sys.stderr,
            )
            return reply, "", finish(runtime)
        failure = "empty reply"
        print("panel chat empty reply", file=sys.stderr)
        if attempt == 1:
            retries += 1
    return "", failure, finish(empty)


def gateway_stream(request: urllib.request.Request, opener, api_key: str, sink) -> tuple[str, str, dict[str, str]]:
    """Read a streamed completion. A JSON body is the same result as a non-stream call."""
    from hermes_swarm.dsml import display_assistant_text
    from hermes_swarm.stream_reply import DsmlStream, parse_sse_events

    failure = "error"
    retries = 0
    http_503 = 0
    empty = {"provider": "", "model": "", "source": ""}

    def finish(payload: dict[str, str]) -> dict[str, str]:
        payload["retries"] = str(retries)
        payload["http_503"] = str(http_503)
        return payload

    def note_runtime(payload: dict, runtime: dict[str, str]) -> None:
        if payload.get("model"):
            runtime["model"] = str(payload.get("model") or "")
            runtime["source"] = "response"
        usage = payload.get("usage")
        if isinstance(usage, dict):
            runtime["prompt_tokens"] = str(usage.get("prompt_tokens") or 0)
            runtime["completion_tokens"] = str(usage.get("completion_tokens") or 0)
            runtime["source"] = runtime.get("source") or "response"

    for attempt in (1, 2):
        emitted = False
        try:
            with opener(request, timeout=180) as response:
                headers = getattr(response, "headers", {}) or {}
                content_type = str(headers.get("Content-Type") or headers.get("content-type") or "")
                if "event-stream" not in content_type.lower():
                    raw = response.read()
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", "replace")
                    if api_key and api_key in raw:
                        raw = raw.replace(api_key, "")
                    try:
                        payload = json.loads(raw) if raw.lstrip().startswith("{") else {}
                    except json.JSONDecodeError:
                        payload = {}
                    runtime = response_runtime(payload if isinstance(payload, dict) else {})
                    reply = completion_text(raw if isinstance(raw, str) else "")
                    if reply:
                        sink({"kind": "text", "text": reply})
                        return reply, "", finish(runtime)
                    failure = "empty reply"
                    if attempt == 1:
                        retries += 1
                        continue
                    return "", failure, finish(runtime)
                pending = ""
                stream = DsmlStream()
                pieces: list[str] = []
                runtime = dict(empty)
                announced: set[str] = set()

                def take(block: str) -> None:
                    nonlocal emitted
                    from hermes_swarm.stream_reply import interpret_event

                    events, _rest = parse_sse_events(block if block.endswith("\n\n") else block + "\n\n")
                    for event in events:
                        data = str(event.get("data") or "")
                        if data.startswith("{") or data.startswith("["):
                            try:
                                payload = json.loads(data)
                            except json.JSONDecodeError:
                                payload = None
                            if isinstance(payload, dict):
                                note_runtime(payload, runtime)
                        info = interpret_event(event)
                        if not info:
                            continue
                        if info["kind"] == "tool" and info.get("name") and info["name"] not in announced and info["phase"] == "started":
                            announced.add(info["name"])
                        if info["kind"] == "text" and info.get("text"):
                            pieces.append(info["text"])
                            emitted = True
                            info = {"kind": "text", "text": stream.push(info["text"])}
                            for name in stream.tools:
                                if name not in announced:
                                    announced.add(name)
                                    sink({"kind": "tool", "name": name, "phase": "started", "preview": "", "duration": 0.0, "error": False})
                        elif info["kind"] != "status":
                            emitted = True
                        sink(info)

                while True:
                    chunk = response.read(4096)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode()
                    pending += chunk.decode("utf-8", "replace")
                    if api_key and api_key in pending:
                        pending = pending.replace(api_key, "")
                    while "\n\n" in pending:
                        raw, pending = pending.split("\n\n", 1)
                        take(raw + "\n\n")
                if pending.strip():
                    take(pending)
                stream.finish()
                raw_text = "".join(pieces).strip()
                reply = display_assistant_text(raw_text) if raw_text else ""
                if reply:
                    return reply, "", finish(runtime)
                failure = "empty reply"
        except urllib.error.HTTPError as exc:
            detail = _http_error_detail(exc, api_key)
            failure = format_gateway_failure(f"http {exc.code}", detail)
            if exc.code == 503:
                http_503 += 1
            if attempt == 1 and not emitted and exc.code in {409, 429, 502, 503, 504}:
                retries += 1
                continue
            return "", failure, finish(empty)
        except TimeoutError:
            failure = "Timeout after 180s"
            if attempt == 1 and not emitted:
                retries += 1
                continue
            return "", failure, finish(empty)
        except Exception as exc:
            failure = "Timeout after 180s" if "timed out" in str(exc).lower() else type(exc).__name__
            if attempt == 1 and not emitted:
                retries += 1
                continue
            return "", failure, finish(empty)
        if attempt == 1 and not emitted:
            retries += 1
            continue
        return "", failure, finish(empty)
    return "", failure, finish(empty)


_MEDIA_MARKER_NAMES = ("herdz-image", "herdz-video", "herdz-zip", "herdz-batch", "civitai-image")


def _is_cut_marker(fragment: str) -> bool:
    """True when fragment is the start of a media marker that lost its closing ]]."""
    if not fragment.startswith("[[") or "]]" in fragment:
        return False
    rest = fragment[2:]
    if not rest:
        return False
    if ":" in rest:
        return rest.split(":", 1)[0] in _MEDIA_MARKER_NAMES
    return any(name.startswith(rest) for name in _MEDIA_MARKER_NAMES)


def _cut_marker_start(text: str) -> int:
    """Index of a media marker that was sliced in half (no closing ]] before the next [[ or the end), else -1."""
    body = text or ""
    pos = 0
    while True:
        i = body.find("[[", pos)
        if i < 0:
            return -1
        end = body.find("]]", i + 2)
        nxt = body.find("[[", i + 2)
        if end < 0 or (0 <= nxt < end):
            stop = nxt if (0 <= nxt and (end < 0 or nxt < end)) else len(body)
            line_end = body.find(chr(10), i + 2)
            if 0 <= line_end < stop:
                stop = line_end
            fragment = body[i:stop].rstrip()
            if fragment == "[[":
                if stop == len(body):
                    return i
            elif _is_cut_marker(fragment):
                return i
        pos = i + 2


def recover_cut_reply(home: Path | None, agent_id: str, reply: str, *, since: float) -> str:
    """Restore a reply whose ending was lost (event stream closed before run.completed).

    The gateway saves the complete final answer in the agent's API session (swarm-panel-<agent>).
    When the panel reply ends with half a media marker, or is a strict prefix of that saved answer
    from this turn, the saved answer is used so no text or image marker is lost.
    """
    import sqlite3

    if home is None or not reply or not agent_id:
        return reply
    from hermes_swarm.hermes_transcript import api_profile, db_for_profile, panel_api_session

    text = reply
    cut = _cut_marker_start(text)
    stripped = text.strip()
    head = (text[:cut] if cut >= 0 else text).strip()
    if len(head) < 40:
        return reply
    try:
        db = db_for_profile(Path(home), api_profile(agent_id))
    except ValueError:
        return reply
    if not db.is_file():
        return reply
    session = panel_api_session(agent_id)
    for _attempt in range(8):
        full = ""
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as connection:
                row = connection.execute(
                    "select content from messages where session_id = ? and role = 'assistant' "
                    "and finish_reason = 'stop' and timestamp >= ? and length(content) > 0 order by id desc limit 1",
                    (session, float(since or 0) - 5),
                ).fetchone()
                full = str(row[0] or "") if row else ""
        except sqlite3.Error:
            full = ""
        if full:
            try:
                from hermes_swarm.dsml import display_assistant_text

                full = display_assistant_text(full) or full
            except Exception:
                pass
            full = full.strip()
            if cut >= 0 and full.startswith(head) and len(full) > len(head):
                return full
            if cut < 0:
                if full.startswith(stripped) and len(full) > len(stripped) and len(stripped) >= 200:
                    return full
                return reply
        elif cut < 0:
            return reply
        time.sleep(0.5)
    if cut >= 0:
        # Could not restore: at least never show half a marker.
        return text[:cut].rstrip()
    return reply


def answer_agent(
    directory: AgentDirectory,
    home: Path | None,
    agent: Agent,
    message: str,
    **kwargs,
) -> dict:
    """One turn. Tracks the in-flight chat so a deploy can see it."""
    from hermes_swarm.hermes_skills import track_chat_turn

    with track_chat_turn(home, agent.id):
        return _answer_agent_work(directory, home, agent, message, **kwargs)


def _answer_agent_work(
    directory: AgentDirectory,
    home: Path | None,
    agent: Agent,
    message: str,
    *,
    api_base: str,
    api_key: str,
    opener,
    images: list | None = None,
    session_key: str = "",
    principal_model: str = "",
    reply_prefix: str = "",
    reply_footer: str = "",
    qa: bool = False,
    files: list[str] | None = None,
    complete: Callable | None = None,
    run_id: str = "",
    catalog_models: list | None = None,
    progress_hook: Callable[[str, str], None] | None = None,
    user_display: str = "",
    skip_chat_export: bool = False,
    include_history: bool = True,
    peer_chars: int = 1500,
    platform_message_id: str = "",
    record: bool = True,
    stream_sink: Callable[[str, str], None] | None = None,
) -> dict:
    """One turn for this agent. The panel shows the topic transcript and runs on an API session."""
    turn_started = time.time()
    if home is not None:
        try:
            from hermes_swarm.creative_studio import maybe_chat_reply

            studio_reply = maybe_chat_reply(home, agent.id, message)
        except Exception:
            studio_reply = ""
        if studio_reply:
            return {"model": "creative-studio", "reply": studio_reply, "session": session_key or agent.id}
    from hermes_swarm.agent_models import load_agent_models
    from hermes_swarm.hermes_transcript import (
        SKIP_PROFILES,
        append_turn,
        bind_thread,
        context_for,
        db_for_profile,
        panel_api_session,
        resolve_chat_target,
    )
    from hermes_swarm.model_catalog import (
        CatalogError,
        complete_direct,
        load_owners,
        provider_for,
        provider_lists_model,
        read_provider_key,
    )
    from hermes_swarm.bot_agents import parse_per_turn_models, resolve_prompt_models
    from hermes_swarm.model_guarantee import mismatch_banner, models_equivalent
    from hermes_swarm.model_routing import provider_chain
    from hermes_swarm.usage_hooks import UsageTimer, log_inference
    from hermes_swarm.qa import QAError, format_qa_footer, run_qa_turn
    from hermes_swarm.skills import SkillNotFound, load_skill, requested_skill_names, requested_skills_context

    active = directory.active_model(session_key or f"panel:{agent.id}")
    saved = load_agent_models(home, agent.id) if home is not None else {"principal": active, "qa": FLASH_MODEL, "qa_enabled": False, "qa_rounds": 1}
    overrides, operator_text = parse_per_turn_models(message)
    prompt_notes: list[str] = []
    if catalog_models:
        connected = {str(row.get("provider") or "") for row in catalog_models}
        natural, operator_text, prompt_notes = resolve_prompt_models(
            operator_text,
            catalog=catalog_models,
            connected_providers=connected,
        )
        for key, value in natural.items():
            overrides.setdefault(key, value)
    default_principal = str(saved.get("principal") or "") if home is not None else ""
    panel_pick = (principal_model or "").strip()
    lookup = session_key or f"panel:{agent.id}"
    sessions = getattr(directory, "sessions", {}) or {}
    explicit_session = session_model(sessions, lookup) if lookup in sessions else ""
    if panel_pick:
        model = overrides.get("principal") or panel_pick or explicit_session or default_principal or FLASH_MODEL
    else:
        model = overrides.get("principal") or explicit_session or default_principal or session_model(sessions, lookup)
    qa_model = str(overrides.get("qa") or saved["qa"])
    qa_wanted = bool(qa or saved.get("qa_enabled") or overrides.get("qa"))
    if agent.id in SKIP_PROFILES:
        raise BotUIError("agent is not available")
    if os.environ.get("HERMES_SWARM_BOT_DEMO") == "1":
        return {"model": model, "reply": f"pong\n\n```python\nprint({agent.id!r})\n```", "session": session_key or agent.id}
    owners = load_owners(home / "swarm-bot" / "model-owners.json") if home is not None else {}
    provider = provider_for(model, owners)
    if provider == "fal":
        raise BotUIError("fal.ai is for image, video, and audio")
    api_profile, session_id = resolve_chat_target(home, agent)
    prior: list[dict[str, str]] = []
    peer_digest = ""
    if home is not None and include_history and api_profile not in SKIP_PROFILES:
        from hermes_swarm.prompt_budget import (
            history_turns,
            peer_chars as capped_peer_chars,
            wants_peer_context,
        )

        peer_budget = capped_peer_chars(peer_chars) if wants_peer_context(message, directory.agents) else 0
        built = context_for(
            home,
            agent,
            peer_budget_chars=peer_budget,
            turn_limit=history_turns(),
            agents=list(directory.agents.values()),
        )
        api_profile = str(built.get("profile") or api_profile)
        session_id = str(built.get("session") or session_id)
        loaded = built.get("turns") if isinstance(built.get("turns"), list) else []
        prior = [item for item in loaded if isinstance(item, dict)]
        peer_digest = str(built.get("peer_digest") or "")
    skill_text = ""
    skill_snapshot = "[]"
    preamble = ""
    skill_context = ""
    if home is not None:
        try:
            from hermes_swarm.hermes_skills import enabled_snapshot, turn_preamble

            skill_snapshot = enabled_snapshot(home, agent.id)
            preamble = turn_preamble(home, agent.id)
        except Exception:
            skill_snapshot = "[]"
            preamble = ""
    if home is not None:
        try:
            skill_context = requested_skills_context(home, agent.id, operator_text)
        except SkillNotFound as exc:
            return {"model": model, "reply": str(exc), "session": session_id}
        if skill_context:
            names = requested_skill_names(operator_text)
            if agent.id == "ui-reverse":
                names = ["res", *names]
            for name in names:
                try:
                    skill_text = load_skill(home, agent.id, name)
                    break
                except SkillNotFound:
                    continue
    if peer_digest:
        peer_digest = history_message("assistant", peer_digest)
    from hermes_swarm.prompt_budget import assemble_user_prompt, history_turns, routing_guardrail
    from hermes_swarm.health_status import compact_digest, load_status

    health_digest = ""
    if agent.id == "general" and home is not None:
        try:
            health_digest = compact_digest(load_status(home))
        except Exception:
            health_digest = ""
    if agent.id == "paid-media-expert":
        try:
            from hermes_swarm.paid_media import chat_digest

            paid_digest = chat_digest(home)
            health_digest = (health_digest + "\n\n" + paid_digest).strip() if health_digest else paid_digest
        except Exception:
            pass
    if home is not None and agent.id not in {"captain-first-mate"}:
        try:
            from hermes_swarm.agent_memory import append_turn as remember_turn, digest as memory_digest_for

            remember_turn(Path(home), agent.id, operator_text or message, role="user")
            memory_digest = memory_digest_for(Path(home), agent.id)
            if memory_digest:
                health_digest = (health_digest + "\n\n" + memory_digest).strip() if health_digest else memory_digest
        except Exception:
            pass
    prompt = assemble_user_prompt(
        preamble=preamble,
        roster=orchestrator_roster(directory.agents) if agent.id == "general" else "",
        skill_context=skill_context,
        operator_text=operator_text,
        guardrail=routing_guardrail(operator_text),
        peer_digest=peer_digest,
        health_digest=health_digest,
    )
    window = history_turns()
    messages = []
    for item in prior[-window:]:
        content = history_message(str(item.get("role") or "user"), str(item.get("text") or ""))
        if content.strip():
            messages.append({"role": item["role"], "content": content})
    messages.append({"role": "user", "content": prompt})
    runtime: dict[str, str] = {"provider": "", "model": "", "source": ""}

    def _direct_key(provider_name: str) -> str:
        if home is None or not provider_name:
            return ""
        return read_provider_key(home, provider_name)

    def run_complete(chosen: str, payload: list[dict[str, str]], *, kind: str = "chat") -> dict:
        if complete is not None:
            produced = complete(chosen, payload)
            if not isinstance(produced, dict):
                produced = {"text": str(produced or "")}
            produced.setdefault("model", chosen)
            reported = produced.get("runtime")
            if not isinstance(reported, dict):
                produced["runtime"] = {"provider": provider or "", "model": str(produced.get("model") or chosen), "source": "complete"}
            elif not reported.get("model"):
                reported["model"] = str(produced.get("model") or chosen)
            return produced
        inline = images or None if chosen == model else None
        last_error = "no provider available"
        timer = UsageTimer()
        failed_retries = 0
        failed_503 = 0
        chain = provider_chain(home, chosen, owners) if home is not None else []
        if not chain:
            chain = [provider_for(chosen, owners)]
        gateway_candidate = provider_for(chosen, owners) or "deepseek"
        tried_gateway = False

        def ask_gateway(model_name: str, provider_name: str, payload: list[dict[str, str]] = payload):
            streaming = kind == "chat" and stream_sink is not None
            if streaming:
                from hermes_swarm.gateway_runs import stream_run

                def approval_policy(info: dict) -> str | None:
                    if home is None:
                        return None
                    from hermes_swarm.access_mode import auto_approval_choice

                    return auto_approval_choice(
                        home,
                        agent.id,
                        str(info.get("tool") or ""),
                        str(info.get("summary") or info.get("detail") or ""),
                    )

                ran = stream_run(
                    api_base,
                    api_key,
                    api_profile,
                    model_name,
                    provider_name,
                    payload,
                    opener,
                    stream_sink,
                    session_id=panel_api_session(agent.id),
                    approval_policy=approval_policy,
                )
                if ran is not None:
                    return ran
            request = completion_request(
                api_base,
                api_key,
                api_profile,
                model_name,
                payload,
                provider_name,
                stream=streaming,
            )
            if streaming:
                return gateway_stream(request, opener, api_key, stream_sink)
            return gateway_reply(request, opener, api_key)

        for chosen_provider in chain:
            if not chosen_provider:
                continue
            chosen_runtime: dict[str, str] = {"provider": "", "model": "", "source": ""}
            direct_key = _direct_key(chosen_provider)
            # Profile chat uses the gateway agent. A direct DeepSeek call skips
            # plugins, toolsets, and DSML recovery. Council, the QA judge, and
            # non-gateway providers still use complete_direct.
            route_gateway = kind == "chat" and bool(api_key) and chosen_provider == "deepseek"
            try:
                if route_gateway:
                    if tried_gateway:
                        continue
                    tried_gateway = True
                    text, failure, chosen_runtime = ask_gateway(chosen, "deepseek")
                    if chosen_runtime.get("stop_fallback") == "1":
                        last_error = failure or last_error
                        break
                    if not text:
                        last_error = failure
                        failed_retries += 1 + int(chosen_runtime.get("retries") or 0)
                        failed_503 += int(chosen_runtime.get("http_503") or 0)
                        continue
                elif direct_key:
                    catalog_hit = any(
                        isinstance(row, dict)
                        and str(row.get("id") or "") == chosen
                        and (
                            str(row.get("provider") or "") == chosen_provider
                            or chosen_provider in {str(item) for item in (row.get("providers") or [])}
                        )
                        for row in (catalog_models or [])
                    )
                    if not catalog_hit and not provider_lists_model(home, chosen_provider, chosen):
                        continue
                    text = complete_direct(
                        chosen_provider,
                        chosen,
                        payload,
                        direct_key,
                        opener=opener,
                        images=inline,
                        runtime=chosen_runtime,
                    )
                elif api_key and chosen_provider in {"", "deepseek", gateway_candidate} and not tried_gateway:
                    tried_gateway = True
                    text, failure, chosen_runtime = ask_gateway(chosen, chosen_provider or "deepseek")
                    if chosen_runtime.get("stop_fallback") == "1":
                        last_error = failure or last_error
                        break
                    if not text:
                        last_error = failure
                        failed_retries += 1 + int(chosen_runtime.get("retries") or 0)
                        failed_503 += int(chosen_runtime.get("http_503") or 0)
                        continue
                else:
                    continue
            except (BotUIError, CatalogError) as exc:
                last_error = str(exc)
                failed_retries += 1
                continue
            served_model = str(chosen_runtime.get("model") or chosen)
            served_provider = str(chosen_runtime.get("provider") or chosen_provider)
            prompt_t = int(chosen_runtime.get("prompt_tokens") or 0)
            completion_t = int(chosen_runtime.get("completion_tokens") or 0)
            log_inference(
                home,
                agent=agent.id,
                kind=kind,
                requested_provider=provider_for(chosen, owners),
                served_provider=served_provider,
                requested_model=chosen,
                served_model=served_model,
                prompt_tokens=prompt_t,
                completion_tokens=completion_t,
                duration_ms=timer.ms(),
                cost_override=str(chosen_runtime.get("cost") or "") or None,
                cost_estimated=chosen_runtime.get("cost_estimated") == "1",
                run_id=run_id,
                retries=failed_retries + int(chosen_runtime.get("retries") or 0),
                http_503=failed_503 + int(chosen_runtime.get("http_503") or 0),
                skills_snapshot=skill_snapshot,
            )
            return {
                "text": text,
                "model": served_model,
                "tokens": {"prompt": prompt_t, "completion": completion_t},
                "cost": str(chosen_runtime.get("cost") or ""),
                "runtime": chosen_runtime,
                "served_provider": served_provider,
            }
        if api_key and not tried_gateway:
            chosen_runtime = {"provider": "", "model": "", "source": ""}
            text, failure, chosen_runtime = ask_gateway(chosen, gateway_candidate)
            if chosen_runtime.get("stop_fallback") == "1":
                last_error = failure or last_error
            elif text:
                served_model = str(chosen_runtime.get("model") or chosen)
                served_provider = str(chosen_runtime.get("provider") or gateway_candidate)
                prompt_t = int(chosen_runtime.get("prompt_tokens") or 0)
                completion_t = int(chosen_runtime.get("completion_tokens") or 0)
                log_inference(
                    home,
                    agent=agent.id,
                    kind=kind,
                    requested_provider=gateway_candidate,
                    served_provider=served_provider,
                    requested_model=chosen,
                    served_model=served_model,
                    prompt_tokens=prompt_t,
                    completion_tokens=completion_t,
                    duration_ms=timer.ms(),
                    cost_override=str(chosen_runtime.get("cost") or "") or None,
                    cost_estimated=chosen_runtime.get("cost_estimated") == "1",
                    run_id=run_id,
                    retries=failed_retries + int(chosen_runtime.get("retries") or 0),
                    http_503=failed_503 + int(chosen_runtime.get("http_503") or 0),
                    skills_snapshot=skill_snapshot,
                )
                return {
                    "text": text,
                    "model": served_model,
                    "tokens": {"prompt": prompt_t, "completion": completion_t},
                    "cost": str(chosen_runtime.get("cost") or ""),
                    "runtime": chosen_runtime,
                    "served_provider": served_provider,
                }
            else:
                last_error = failure
        if str(last_error).startswith(("Gateway ", "Failed:", "Stopped")) or last_error in {"Interrupted", "Stopped"}:
            raise BotUIError(str(last_error))
        raise BotUIError(format_gateway_failure(last_error) if "Model returned" in last_error else f"Model error: {last_error}")

    print(f"panel chat route provider={provider or '-'} requested={model}", file=sys.stderr)
    first = run_complete(model, messages, kind="chat")
    from hermes_swarm.dsml import display_assistant_text

    reply = display_assistant_text(str(first.get("text") or "")) or str(first.get("text") or "")
    runtime = first.get("runtime") or runtime
    served = str(runtime.get("model") or first.get("model") or "")
    served_provider = str(runtime.get("provider") or first.get("served_provider") or "")
    if not models_equivalent(model, served):
        served_label = f"{served_provider} {served}".strip() or served or "unknown"
        raise BotUIError(
            f"Model guarantee failed: you selected {model}, but the API served {served_label}. "
            "The reply was not saved. Check Connections or pick another model."
        )
    mismatch = ""
    if prompt_notes:
        reply = "\n".join(prompt_notes) + "\n\n" + reply
    print(
        f"panel chat served provider={runtime.get('provider') or '-'} model={runtime.get('model') or '-'} source={runtime.get('source') or '-'}",
        file=sys.stderr,
    )
    qa_result = None
    if qa_wanted:
        try:
            qa_result = run_qa_turn(
                request=operator_text,
                reply=reply,
                principal=model,
                qa_model=qa_model,
                rounds=int(saved.get("qa_rounds") or 1),
                files=files or [],
                skill_text=skill_text,
                complete=lambda chosen, payload: run_complete(chosen, payload, kind="judge"),
                secrets=[api_key] if api_key else [],
                on_phase=progress_hook,
            )
        except QAError as exc:
            raise BotUIError(str(exc)) from None
        reply = str(qa_result.get("reply") or reply)
    reply_footer = "\n".join(
        part
        for part in (
            reply_footer,
            model_stamp(runtime, provider or "deepseek", model, cost=str(first.get("cost") or "")),
        )
        if part
    )
    if qa_result is not None:
        reply_footer = "\n".join(part for part in (reply_footer, format_qa_footer(qa_result, model, qa_model)) if part)
    if reply_prefix:
        reply = reply_prefix.strip() + "\n\n" + reply
    try:
        reply = recover_cut_reply(home, agent.id, reply, since=turn_started)
    except Exception:
        pass
    if reply_footer and reply_footer not in reply:
        reply = reply.rstrip() + "\n\n" + reply_footer
    try:
        from hermes_swarm.media_library import attach_new_images

        reply = attach_new_images(home, agent.id, reply, since=turn_started)
    except Exception:
        pass
    message_id = ""
    export_row = None
    if home is not None and record and api_profile not in SKIP_PROFILES:
        db = db_for_profile(home, api_profile)
        bind_thread(db, session_id, agent.id, directory.chat_id, agent.topic_id)
        from hermes_swarm.hermes_transcript import save_panel_run_link

        stored_user = (user_display or message).strip()
        message_id = append_turn(
            db,
            session_id,
            stored_user,
            reply,
            home=home,
            agent_id=agent.id,
            run_id=run_id,
            platform_message_id=platform_message_id,
            session_source="panel",
            profile_name=api_profile,
        )
        if message_id and run_id:
            save_panel_run_link(home, agent.id, message_id, run_id)
        try:
            from hermes_swarm.turn_export import save_turn_export

            export_row = save_turn_export(home, agent.id, operator_text, reply, skip=skip_chat_export)
            if export_row and message_id:
                from hermes_swarm.hermes_transcript import save_panel_export_link

                save_panel_export_link(home, agent.id, message_id, export_row)
        except Exception:
            export_row = None
    else:
        export_row = None
    payload = {
        "model": model,
        "reply": reply,
        "session": session_id,
        "run_id": run_id or "",
        "qa_model": qa_model if qa_wanted else "",
        "tokens": first.get("tokens") or {},
        "cost": str(first.get("cost") or ""),
        "model_mismatch": not models_equivalent(model, served),
        "served_model": str(runtime.get("model") or ""),
        "served_provider": str(runtime.get("provider") or first.get("served_provider") or ""),
    }
    if message_id:
        payload["message_id"] = message_id
    if export_row:
        payload["export"] = export_row
    if qa_result is not None:
        payload["qa"] = {
            "verdict": (qa_result.get("verdict") or {}).get("verdict"),
            "changed": bool(qa_result.get("changed")),
            "steps": qa_result.get("steps") or [],
        }
    return payload


def consume_telegram_commands(directory: AgentDirectory, home: Path) -> int:
    """Create or retarget agents from commands the gateway already stored.

    The first call records the commands already in the database and does not
    replay them. Later calls apply only new /novoagente, /v4, and /flash lines.
    """
    from hermes_swarm.hermes_transcript import command_rows

    seen_path = home / "swarm-bot" / "seen-commands.json"
    seen: list[str] = []
    if seen_path.is_file():
        try:
            loaded = json.loads(seen_path.read_text(encoding="utf-8"))
            seen = [str(item) for item in (loaded.get("ids") or [])]
        except (OSError, json.JSONDecodeError):
            seen = []
    seen_set = set(seen)
    rows = command_rows(home)
    if not seen_path.is_file():
        _write_seen(seen_path, [key for key, _text, _thread in rows])
        return 0
    applied = 0
    for key, text, thread in rows:
        if key in seen_set:
            continue
        seen.append(key)
        seen_set.add(key)
        session_key = "telegram"
        if thread:
            for agent in directory.agents.values():
                if agent.topic_id == thread:
                    session_key = f"panel:{agent.id}"
                    break
        try:
            directory.command(text, session_key, True)
            applied += 1
        except AgentError:
            continue
    _write_seen(seen_path, seen[-500:])
    return applied


def _write_seen(path: Path, ids: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ids": ids}, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def consume_ui_reverse_uploads(directory: AgentDirectory, home: Path) -> int:
    """Run a study when topic 24 received a photo or zip the gateway already cached."""
    from hermes_swarm.cli import _file_secret
    from hermes_swarm.model_catalog import label_for
    from hermes_swarm.skills import SkillNotFound, load_skill
    from hermes_swarm.ui_reverse import load_study_config, run_study, save_last_ledger
    from hermes_swarm.ui_reverse_inbox import load_upload_state, pending_bundle, save_upload_state, send_build, stage_media

    agent = directory.agents.get("ui-reverse")
    thread = agent.topic_id if agent and agent.topic_id else "24"
    state_path = home / "swarm-bot" / "seen-uploads.json"
    state = load_upload_state(state_path)
    if not state_path.is_file():
        from hermes_swarm.ui_reverse_inbox import thread_messages

        existing = thread_messages(home, thread, 0)
        state.setdefault("message_ids", {})[thread] = max((item[1] for item in existing), default=0)
        save_upload_state(state_path, state)
        return 0
    bundle = pending_bundle(home, state, thread_id=thread)
    if bundle is None:
        return 0
    files, newest_id = bundle
    state.setdefault("message_ids", {})["24" if thread == "24" else thread] = newest_id
    if not files:
        save_upload_state(state_path, state)
        return 0
    chosen = directory.active_model("panel:ui-reverse")
    options = load_study_config(home)
    from hermes_swarm.model_catalog import HYDROGEN_MODEL

    if chosen in {"deepseek-flash", "deepseek-v4-pro", HYDROGEN_MODEL}:
        options["reason_model"] = chosen
    model = options["reason_model"]
    inbox = home / "ui-reverse" / "inbox" / f"telegram-{newest_id}"
    output = home / "ui-reverse" / "out" / "telegram-latest"
    try:
        method_skill = load_skill(home, "ui-reverse", "res")
    except SkillNotFound as exc:
        print(f"ui-reverse telegram {exc}", file=sys.stderr)
        return 0
    try:
        result = run_study(
            stage_media(files, inbox),
            output,
            gemini_key=_file_secret("GEMINI_API_KEY"),
            deepseek_key=_file_secret("DEEPSEEK_API_KEY"),
            reason_model=model,
            vision_model=options["vision_model"],
            review_model=options["review_model"],
            reasoning_effort=options["reasoning_effort"],
            method_skill=method_skill,
        )
    except UiReverseError as exc:
        print(f"ui-reverse telegram {str(exc)[:120]}", file=sys.stderr)
        if "is missing" not in str(exc):
            save_upload_state(state_path, state)
        return 0
    state.setdefault("files", []).extend(str(path) for path in files)
    save_upload_state(state_path, state)
    if isinstance(result.get("ledger"), dict):
        save_last_ledger(home, result["ledger"])
    token, chat_id = _telegram_target(home)
    caption = (
        f"BUILD.md · {result.get('screens', 0)} images · "
        f"vision {label_for(str(result.get('vision_model') or ''))} · "
        f"review {label_for(str(result.get('review_model') or ''))} · "
        f"text {label_for(str(result.get('reason_model') or model))} · "
        f"reasoning {result.get('reasoning_effort') or options['reasoning_effort']}"
    )
    send_build(token, chat_id, thread, Path(str(result["build"])), caption, opener=urllib.request.urlopen)
    return 1


def _telegram_target(home: Path) -> tuple[str, str]:
    """Bot token and chat id. Neither value is returned to the browser."""
    env_path = Path(os.environ.get("HERMES_SWARM_TELEGRAM_ENV", str(home / "secrets" / "telegram.env")))
    token = secret_from_env_file("TELEGRAM_BOT_TOKEN", env_path)
    topics_path = home / "telegram-topics.json"
    chat_id = ""
    if topics_path.is_file():
        try:
            loaded = json.loads(topics_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                chat_id = str(loaded.get("chat_id") or "")
        except (OSError, json.JSONDecodeError):
            chat_id = ""
    if not chat_id:
        chat_id = secret_from_env_file("TELEGRAM_CHAT_ID", env_path)
    return token, chat_id


def consume_topic_attachments(directory: AgentDirectory, home: Path, *, describe, deliver) -> int:
    """Give a file on any forum topic to that topic's agent.

    UI Reverse screenshots and zips stay on the BUILD.md study. The first call
    only remembers messages that are already stored.
    """
    from hermes_swarm.attachments import CHAT_SUFFIXES, model_sees_images, prepare_context
    from hermes_swarm.model_catalog import load_owners, provider_for
    from hermes_swarm.ui_reverse import IMAGE_SUFFIXES
    from hermes_swarm.ui_reverse_inbox import load_upload_state, pending_bundle, save_upload_state, thread_messages

    state_path = home / "swarm-bot" / "seen-topic-files.json"
    state = load_upload_state(state_path)
    agents = [agent for agent in directory.agents.values() if agent.topic_id and not agent.archived]
    if not state_path.is_file():
        for agent in agents:
            rows = thread_messages(home, agent.topic_id, 0)
            state.setdefault("message_ids", {})[agent.topic_id] = max((item[1] for item in rows), default=0)
        save_upload_state(state_path, state)
        return 0
    study_suffixes = IMAGE_SUFFIXES | {".zip"}
    delivered = 0
    for agent in agents:
        bundle = pending_bundle(home, state, thread_id=agent.topic_id, suffixes=CHAT_SUFFIXES)
        if bundle is None:
            continue
        files, newest = bundle
        chosen = [path for path in files if not (agent.id == "ui-reverse" and path.suffix.lower() in study_suffixes)]
        state.setdefault("message_ids", {})[agent.topic_id] = newest
        if not chosen:
            save_upload_state(state_path, state)
            continue

        model = directory.active_model(f"panel:{agent.id}")
        provider = provider_for(model, load_owners(home / "swarm-bot" / "model-owners.json"))
        sees = model_sees_images(provider, model) and provider not in {"", "deepseek"}
        from hermes_swarm.bot_host import profile_owner

        text, images, vision = prepare_context(
            "",
            [(path.name, path.read_bytes()) for path in chosen],
            sees=sees,
            describe=describe,
            home=home,
            session=f"topic-{agent.id}",
            owner=profile_owner(home),
        )
        if vision.get("error"):
            text = "Gemini vision: " + str(vision["error"]) + "\n\n" + text
        if vision.get("seal"):
            text = text.rstrip() + "\n\n" + str(vision["seal"])
        deliver(agent, text, images)
        state.setdefault("files", []).extend(str(path) for path in chosen)
        save_upload_state(state_path, state)
        delivered += 1
    return delivered


def _watch_commands(directory: AgentDirectory, home: Path) -> None:
    while True:
        try:
            consume_telegram_commands(directory, home)
            consume_ui_reverse_uploads(directory, home)
            consume_topic_attachments(directory, home, describe=_describe_for_topic(home), deliver=_deliver_topic_file(directory, home))
            from hermes_swarm.runpod_gen import idle_watch

            idle_watch(home, "runpod-expert", opener=urllib.request.urlopen)
        except Exception as exc:
            print(f"panel command watch {type(exc).__name__}", file=sys.stderr)
        time.sleep(8)


def _describe_for_topic(home: Path):
    def describe(name: str, data: bytes, model: str = "gemini-3.5-flash-lite") -> str:
        from hermes_swarm.attachments import describe_image
        from hermes_swarm.cli import _file_secret

        return describe_image(name, data, _file_secret("GEMINI_API_KEY"), urllib.request.urlopen, model)

    return describe


def _deliver_topic_file(directory: AgentDirectory, home: Path):
    def deliver(agent: Agent, text: str, images: list | None = None) -> None:
        from hermes_swarm.attachments import send_topic_text
        from hermes_swarm.profile_provider import resolve_gateway_api_key

        key_file = Path(os.environ.get("HERMES_SWARM_API_KEY_FILE", str(home / "secrets" / "api-server-key")))
        result = answer_agent(
            directory,
            home,
            agent,
            text,
            api_base=os.environ.get("HERMES_SWARM_API_BASE", "http://127.0.0.1:8642"),
            api_key=resolve_gateway_api_key(home, key_file),
            opener=urllib.request.urlopen,
            images=images,
            session_key=f"panel:{agent.id}",
        )
        reply = result.get("reply") or ""
        seal = next((line for line in text.splitlines() if line.startswith("lido por Gemini")), "")
        if seal and seal not in reply:
            reply = reply.rstrip() + "\n\n" + seal
        token, chat_id = _telegram_target(home)
        try:
            send_topic_text(token, chat_id, agent.topic_id, reply, opener=urllib.request.urlopen)
        except AttachmentError as exc:
            print(f"topic file telegram {str(exc)[:80]}", file=sys.stderr)

    return deliver


def _watch_profile_configs(home: Path) -> None:
    from hermes_swarm.config_guard import audit_all_profiles

    while True:
        try:
            audit_all_profiles(home)
        except Exception as exc:
            print(f"[config_guard] periodic audit failed: {exc}", file=sys.stderr)
        time.sleep(120)


def main() -> None:
    host = os.environ.get("HERMES_SWARM_BOT_HOST", "127.0.0.1")
    port = int(os.environ.get("HERMES_SWARM_BOT_PORT", "9120"))
    store = Path(os.environ.get("HERMES_SWARM_BOT_STORE", "/srv/hermes/swarm-bot/agents.json"))
    sessions = Path(os.environ.get("HERMES_SWARM_BOT_SESSIONS", "/srv/hermes/swarm-bot/session-models.json"))
    password = Path(os.environ.get("HERMES_SWARM_BOT_PASSWORD_FILE", "/srv/hermes/secrets/dashboard-password")).read_text(encoding="utf-8").strip()
    secret_path = Path(os.environ.get("HERMES_SWARM_BOT_SECRET_FILE", "/srv/hermes/secrets/bot-ui-session"))
    from hermes_swarm.secret_files import create_secret_exclusive, tighten_secret_file

    if not secret_path.is_file():
        create_secret_exclusive(secret_path, (os.urandom(32).hex() + "\n").encode())
    tighten_secret_file(secret_path)
    directory = AgentDirectory(store, sessions)
    catalog = Catalog(Path(os.environ.get("HERMES_SWARM_CONNECTIONS", "/srv/hermes/swarm-bot/connections.json")))
    if os.environ.get("HERMES_SWARM_BOT_LIVE") == "1":
        from hermes_swarm.bot_host import live_directory

        directory = live_directory(store, sessions)
    key_file = Path(os.environ.get("HERMES_SWARM_API_KEY_FILE", "/srv/hermes/secrets/api-server-key"))
    home = Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    from hermes_swarm.profile_provider import resolve_gateway_api_key, sync_profile_env_keys, sync_profile_gateway_keys

    api_key = resolve_gateway_api_key(home, key_file)
    if os.environ.get("HERMES_SWARM_BOT_LIVE") == "1" and api_key:
        try:
            sync_profile_gateway_keys(home, api_key)
        except Exception:
            pass
    if os.environ.get("HERMES_SWARM_BOT_LIVE") == "1":
        try:
            sync_profile_env_keys(home)
        except Exception:
            pass
    if os.environ.get("HERMES_SWARM_BOT_LIVE") == "1":
        threading.Thread(target=_watch_commands, args=(directory, home), daemon=True).start()
        threading.Thread(target=_watch_profile_configs, args=(home,), daemon=True).start()
    server = make_server(
        host,
        port,
        directory,
        password,
        secret_path.read_text(encoding="utf-8").strip().encode(),
        os.environ.get("HERMES_SWARM_API_BASE", "http://127.0.0.1:8642"),
        api_key,
        catalog,
        hermes_home=home,
        token_store=Path(os.environ.get("HERMES_SWARM_TOKEN_STORE", "/srv/hermes/secrets/connection-tokens.bin")),
        telegram_session_path=Path(os.environ.get("HERMES_SWARM_TELEGRAM_SESSION", "/srv/hermes/secrets/telegram-user.session")),
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
