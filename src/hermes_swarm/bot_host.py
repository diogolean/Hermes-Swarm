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


def profile_owner(home: Path) -> tuple[int, int] | None:
    """Uid and gid Hermes uses for profile files. Host root is not that user."""
    profiles = home / "profiles"
    if not profiles.is_dir():
        return None
    for path in sorted(profiles.iterdir()):
        if path.is_dir() and path.stat().st_uid not in {0}:
            stat = path.stat()
            return stat.st_uid, stat.st_gid
    return None


def data_owner(home: Path) -> tuple[int, int]:
    """Owner the gateway can read. Root-owned files are moved to the data dir user."""
    found = profile_owner(home)
    if found is not None:
        return found
    try:
        info = home.stat()
    except OSError:
        info = None
    if info is not None and info.st_uid != 0:
        return info.st_uid, info.st_gid
    return 10000, 10000


def apply_data_owner(path: Path, home: Path, mode: int) -> None:
    path.chmod(mode)
    uid, gid = data_owner(home)
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass


def _write_profile_file(folder: Path, name: str, text: str, owner: tuple[int, int] | None) -> None:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    # config.yaml is readable by the gateway user. Secrets stay in .env at 0600.
    if name == ".env":
        mode = 0o600
    elif name == "config.yaml":
        mode = 0o640
    else:
        mode = 0o644
    path.chmod(mode)
    target = owner if owner is not None else data_owner(folder.parent.parent if folder.parent.name == "profiles" else folder)
    try:
        os.chown(path, target[0], target[1])
    except OSError:
        pass


def write_profile(home: Path, agent: Agent) -> None:
    """Write a profile directory. The config has no model pin."""
    target = home / "profiles" / agent.id
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o755)
    owner = profile_owner(home)
    if owner is not None:
        os.chown(target, owner[0], owner[1])
    for name, text in profile_files(agent).items():
        _write_profile_file(target, name, text, owner)


def install_on_host(
    agent: Agent,
    files: dict[str, str],
    *,
    home: Path,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    command: list[str] | None = None,
) -> None:
    from hermes_swarm.hermes_skills import is_captain

    if is_captain(agent.id):
        return
    target = home / "profiles" / agent.id
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o755)
    owner = profile_owner(home)
    if owner is not None:
        os.chown(target, owner[0], owner[1])
    for name, text in files.items():
        _write_profile_file(target, name, text, owner)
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
        lowered = detail.lower()
        benign = "already" in lowered or ("pnpm" in lowered and "error:" not in lowered)
        if not benign:
            raise RuntimeError(detail[:200] or "profile install failed")
    secret = Path(os.environ.get("HERMES_SWARM_SECRETS_FILE", "/srv/hermes/secrets/hermes.env"))
    if secret.is_file():
        from hermes_swarm.profile_provider import ensure_profile_provider, read_env_value

        key = read_env_value(secret, "DEEPSEEK_API_KEY")
        if key:
            ensure_profile_provider(home, agent.id, key)
    from hermes_swarm.profile_provider import copy_profile_gateway_key, resolve_gateway_api_key

    key_file = Path(os.environ.get("HERMES_SWARM_API_KEY_FILE", str(home / "secrets" / "api-server-key")))
    gateway = resolve_gateway_api_key(home, key_file if key_file.is_file() else None)
    if gateway:
        copy_profile_gateway_key(home, agent.id, gateway)
    from hermes_swarm.profile_provider import copy_profile_env_key, resolve_profile_env_key

    civitai_key = resolve_profile_env_key(home, "CIVITAI_API_KEY")
    if civitai_key:
        copy_profile_env_key(home, agent.id, "CIVITAI_API_KEY", civitai_key)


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


def rename_forum_topic(agent: Agent, previous_name: str, *, token: str, chat_id: str, topics_path: Path, opener=None) -> None:
    """Rename the forum topic and the local map key. General's thread can be renamed too."""
    if previous_name == agent.name:
        return
    if agent.topic_id and token and chat_id:
        kwargs = {"opener": opener} if opener is not None else {}
        telegram_method(
            token,
            "editForumTopic",
            {"chat_id": chat_id, "message_thread_id": int(agent.topic_id), "name": agent.name[:128]},
            **kwargs,
        )
    if not topics_path.parent.is_dir():
        return
    state: dict = {}
    if topics_path.is_file():
        try:
            loaded = json.loads(topics_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}
    topics = state.get("topics")
    if not isinstance(topics, dict):
        topics = {}
    if previous_name and previous_name != agent.name:
        topics.pop(previous_name, None)
    if agent.topic_id:
        topics[agent.name] = agent.topic_id
    state["topics"] = topics
    topics_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    topics_path.chmod(0o600)


def close_forum_topic(agent: Agent, *, token: str, chat_id: str, opener=None) -> None:
    """Remove the forum topic so the agent disappears from Telegram. General stays."""
    if not agent.topic_id or agent.topic_id == "1":
        return
    kwargs = {"opener": opener} if opener is not None else {}
    payload = {"chat_id": chat_id, "message_thread_id": int(agent.topic_id)}
    try:
        telegram_method(token, "deleteForumTopic", payload, **kwargs)
    except Exception:
        telegram_method(token, "closeForumTopic", payload, **kwargs)


def remember_topic(path: Path, agent: Agent) -> None:
    """Store a thread id beside the existing topic map. The chat id is left untouched."""
    if not agent.topic_id or not agent.name:
        return
    state: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}
    topics = state.get("topics")
    if not isinstance(topics, dict):
        topics = {}
    topics[agent.name] = agent.topic_id
    state["topics"] = topics
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def forget_topic(path: Path, agent: Agent) -> None:
    """Drop one topic from the map after its forum thread is removed."""
    if not path.is_file():
        return
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(loaded, dict):
        return
    topics = loaded.get("topics")
    if not isinstance(topics, dict):
        return
    topics.pop(agent.name, None)
    topics.pop(agent.id, None)
    loaded["topics"] = topics
    path.write_text(json.dumps(loaded, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def retire_hermes_profile(agent: Agent) -> None:
    """Drop the profile from the native Hermes registry. General is not deleted."""
    if agent.id in {"general", "default"}:
        return
    container = os.environ.get("HERMES_SWARM_GATEWAY_CONTAINER", "hermes-swarm-gateway-1")
    completed = subprocess.run(
        ["docker", "exec", container, "hermes", "profile", "delete", agent.id, "-y"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode == 0:
        return
    detail = (completed.stderr or completed.stdout or "").lower()
    if "not found" in detail or "no profile" in detail or "unknown profile" in detail:
        return
    raise RuntimeError((completed.stderr or completed.stdout or "profile delete failed").strip()[:200])


def rewrite_config_routes(config_path: Path, routes: list[dict]) -> None:
    text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    if "  profile_routes: []" not in text and "  # hermes-swarm-topics: begin" not in text:
        raise RuntimeError("profile_routes block was not found")
    updated = install_routes(text, routes)
    config_path.write_text(updated, encoding="utf-8")
    home = config_path.parent
    apply_data_owner(config_path, home, 0o640)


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

    topics_path = home / "telegram-topics.json"

    def remember(agent: Agent) -> None:
        remember_topic(topics_path, agent)

    def rename(agent: Agent, previous_name: str) -> None:
        rename_forum_topic(agent, previous_name, token=token, chat_id=chat_id, topics_path=topics_path)

    def retire(agent: Agent) -> None:
        retire_hermes_profile(agent)

    directory = AgentDirectory(
        store,
        sessions,
        chat_id=chat_id,
        user_ids=user_ids,
        install_profile=install,
        ensure_topic=ensure,
        close_topic=close,
        rewrite_routes=rewrite,
        hermes_home=home,
        retire_profile=retire,
        remember_topic=remember,
        rename_topic=rename,
    )
    try:
        directory.refresh()
    except Exception:
        pass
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
