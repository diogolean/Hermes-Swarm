"""Host-side effects for Hermes Swarm Bot.

Profile files, Telegram topics, and route rewrites stay on the VM.
Callbacks are injected so tests never call Telegram or Docker.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Callable

from hermes_swarm.bot_agents import Agent, dump_store, profile_files
from hermes_swarm.bot_ui import AgentDirectory
from hermes_swarm.telegram_topics import install_routes, telegram_method


def write_profile(home: Path, agent: Agent) -> None:
    """Write a profile directory. The config has no model pin."""
    target = home / "profiles" / agent.id
    target.mkdir(parents=True, exist_ok=True)
    for name, text in profile_files(agent).items():
        path = target / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)


def install_on_host(
    agent: Agent,
    files: dict[str, str],
    *,
    home: Path,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    command: list[str] | None = None,
) -> None:
    target = home / "profiles" / agent.id
    target.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = target / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
    run = runner or subprocess.run
    argv = command or [
        "docker",
        "exec",
        os.environ.get("HERMES_SWARM_GATEWAY_CONTAINER", "hermes-swarm-gateway-1"),
        "hermes",
        "profile",
        "install",
        f"/opt/data/profiles/{agent.id}",
        "--name",
        agent.id,
        "-y",
    ]
    completed = run(argv, check=False, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "profile install failed").strip()
        if "already" not in detail.lower():
            raise RuntimeError(detail[:200] or "profile install failed")
    secret = Path(os.environ.get("HERMES_SWARM_SECRETS_FILE", "/srv/hermes/secrets/hermes.env"))
    if secret.is_file():
        from hermes_swarm.profile_provider import ensure_profile_provider, read_env_value

        key = read_env_value(secret, "DEEPSEEK_API_KEY")
        if key:
            ensure_profile_provider(home, agent.id, key)


def ensure_forum_topic(agent: Agent, *, token: str, chat_id: str, opener=None) -> str:
    """Create the forum topic once. General stays on the built-in thread."""
    if agent.id == "general":
        return agent.topic_id or "1"
    if agent.topic_id:
        return agent.topic_id
    kwargs = {"opener": opener} if opener is not None else {}
    body = telegram_method(
        token,
        "createForumTopic",
        {"chat_id": chat_id, "name": agent.name[:128]},
        **kwargs,
    )
    result = body.get("result") or {}
    thread_id = str(result.get("message_thread_id") or "")
    if not thread_id.isdigit():
        raise RuntimeError("telegram topic id was not numeric")
    return thread_id


def close_forum_topic(agent: Agent, *, token: str, chat_id: str, opener=None) -> None:
    if not agent.topic_id or agent.topic_id == "1":
        return
    kwargs = {"opener": opener} if opener is not None else {}
    telegram_method(
        token,
        "closeForumTopic",
        {"chat_id": chat_id, "message_thread_id": int(agent.topic_id)},
        **kwargs,
    )


def rewrite_config_routes(config_path: Path, routes: list[dict]) -> None:
    text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    if "  profile_routes: []" not in text and "  # hermes-swarm-topics: begin" not in text:
        raise RuntimeError("profile_routes block was not found")
    updated = install_routes(text, routes)
    config_path.write_text(updated, encoding="utf-8")
    config_path.chmod(0o600)


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def apply_topic_map(agents: dict, topics: dict) -> bool:
    """Fill empty topic ids from the forum map. General stays on thread 1."""
    changed = False
    normalized = {str(name).lower().replace(" ", "-"): str(thread) for name, thread in topics.items()}
    for agent in agents.values():
        if agent.topic_id:
            continue
        if agent.id == "general":
            agent.topic_id = normalized.get("general", "1")
            changed = True
            continue
        thread = normalized.get(agent.id) or normalized.get(agent.name.lower().replace(" ", "-"))
        if thread and thread.isdigit():
            agent.topic_id = thread
            changed = True
    return changed


def live_directory(store: Path, sessions: Path) -> AgentDirectory:
    """Directory whose saves install profiles and Telegram topics on this host."""
    home = Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    env = read_env_file(Path(os.environ.get("HERMES_SWARM_TELEGRAM_ENV", "/srv/hermes/secrets/telegram.env")))
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    raw_users = env.get("TELEGRAM_ALLOWED_USER_IDS", "")
    user_ids = tuple(part.strip() for part in raw_users.split(",") if part.strip())
    config_path = home / "config.yaml"

    def install(agent: Agent, files: dict[str, str]) -> None:
        install_on_host(agent, files, home=home)

    def ensure(agent: Agent) -> str:
        return ensure_forum_topic(agent, token=token, chat_id=chat_id)

    def close(agent: Agent) -> None:
        close_forum_topic(agent, token=token, chat_id=chat_id)

    def rewrite(routes: list[dict]) -> None:
        rewrite_config_routes(config_path, routes)

    directory = AgentDirectory(
        store,
        sessions,
        chat_id=chat_id,
        user_ids=user_ids,
        install_profile=install,
        ensure_topic=ensure,
        close_topic=close,
        rewrite_routes=rewrite,
    )
    topics_path = home / "telegram-topics.json"
    topics = {}
    if topics_path.is_file():
        try:
            loaded = json.loads(topics_path.read_text(encoding="utf-8"))
            topics = loaded.get("topics") or {}
        except (OSError, json.JSONDecodeError):
            topics = {}
    if apply_topic_map(directory.agents, topics):
        try:
            directory.save()
        except Exception:
            dump_store(directory.store_path, directory.agents)
    return directory


def topic_state(path: Path, agent: Agent) -> None:
    """Remember the thread id next to the built-in topic map."""
    current = {}
    if path.is_file():
        current = json.loads(path.read_text(encoding="utf-8"))
    if agent.topic_id:
        current[agent.name] = agent.topic_id
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
