"""Give every Hermes profile the default DeepSeek provider.

The API key is copied into the profile ``.env`` from the operator secret
file. It is never written into ``config.yaml``, git, or a log line.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Callable
from urllib.request import Request

from hermes_swarm.inference.deepseek import DEEPSEEK_BASE_URL, ECONOMY_MODEL

PROVIDER = "deepseek"
KEY_NAME = "DEEPSEEK_API_KEY"
GATEWAY_KEY_NAME = "API_SERVER_KEY"
CHAT_URL = DEEPSEEK_BASE_URL + "/v1/chat/completions"
BEGIN = "# hermes-swarm-provider: begin"
END = "# hermes-swarm-provider: end"
MODEL_BLOCK = "\n".join(
    [
        BEGIN,
        "model:",
        f"  provider: {PROVIDER}",
        f"  default: {ECONOMY_MODEL}",
        "  base_url: https://api.deepseek.com/v1",
        END,
    ]
)


class ProfileProviderError(ValueError):
    """A profile cannot inherit the default provider."""


def read_env_value(path: Path, name: str) -> str:
    if not path.is_file():
        return ""
    prefix = name + "="
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip().strip('"').strip("'")
    return ""


def ensure_model_text(text: str) -> str:
    """Insert or replace the managed provider block. Other lines stay put."""
    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.DOTALL)
    if BEGIN in text and END in text:
        return pattern.sub(MODEL_BLOCK, text, count=1)
    body = text.lstrip("\n")
    if not body:
        return MODEL_BLOCK + "\n"
    return MODEL_BLOCK + "\n\n" + body


def assert_profile_home(home: Path) -> Path:
    resolved = home.expanduser().resolve()
    if "omini" in str(resolved).lower():
        raise ProfileProviderError("refusing an Omni directory")
    default_home = (Path.home() / ".hermes").resolve()
    if resolved == default_home:
        raise ProfileProviderError("refusing the default Hermes home")
    return resolved


def _own(path: Path) -> None:
    owner = os.environ.get("HERMES_SWARM_BOT_OWNER", "")
    if ":" not in owner:
        return
    uid, gid = owner.split(":", 1)
    os.chown(path, int(uid), int(gid))


def _excluded(profile: str) -> bool:
    from hermes_swarm.hermes_skills import is_captain

    return is_captain(profile)


def ensure_profile_provider(home: Path, profile: str, api_key: str) -> None:
    """Point one installed profile at deepseek-flash and store the key in ``.env``."""
    if _excluded(profile):
        return
    root = assert_profile_home(home)
    key = api_key.strip()
    if not key or "\n" in key or "\r" in key:
        raise ProfileProviderError(f"{profile} has no provider key")
    folder = root / "profiles" / profile
    if not folder.is_dir():
        raise ProfileProviderError(f"{profile} is not installed")
    config = folder / "config.yaml"
    current = config.read_text(encoding="utf-8") if config.is_file() else ""
    if key in current:
        raise ProfileProviderError(f"{profile} config must not contain the provider key")
    updated = ensure_model_text(current)
    if key in updated:
        raise ProfileProviderError(f"{profile} config must not contain the provider key")
    config.write_text(updated if updated.endswith("\n") else updated + "\n", encoding="utf-8")
    config.chmod(0o600)
    _own(config)
    from hermes_swarm.secret_files import write_secret_text

    env_path = folder / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    prefix = KEY_NAME + "="
    kept = [line for line in lines if not line.startswith(prefix) and not line.startswith("export " + prefix)]
    kept.append(prefix + key)
    write_secret_text(env_path, "\n".join(kept) + "\n")
    _own(env_path)


def resolve_gateway_api_key(home: Path, key_file: Path | None = None) -> str:
    """Use the key Hermes loads from the home ``.env``. That file overrides the process env."""
    preferred = read_env_value(home / ".env", GATEWAY_KEY_NAME)
    if preferred:
        return preferred
    if key_file is not None and key_file.is_file():
        from hermes_swarm.secret_files import tighten_secret_file

        tighten_secret_file(key_file)
        text = key_file.read_text(encoding="utf-8").strip()
        if text and "\n" not in text and "\r" not in text:
            return text
    return os.environ.get(GATEWAY_KEY_NAME, "").strip()


def ensure_profile_gateway_key(home: Path, profile: str, gateway_key: str) -> None:
    """Copy the gateway key into one profile ``.env`` so ``/p/<profile>`` accepts it."""
    if _excluded(profile):
        return
    root = assert_profile_home(home)
    key = gateway_key.strip()
    if not key or "\n" in key or "\r" in key:
        raise ProfileProviderError(f"{profile} has no gateway key")
    folder = root / "profiles" / profile
    if not folder.is_dir():
        raise ProfileProviderError(f"{profile} is not installed")
    config = folder / "config.yaml"
    if config.is_file() and key in config.read_text(encoding="utf-8"):
        raise ProfileProviderError(f"{profile} config must not contain the gateway key")
    from hermes_swarm.secret_files import write_secret_text

    env_path = folder / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    prefix = GATEWAY_KEY_NAME + "="
    kept = [line for line in lines if not line.startswith(prefix) and not line.startswith("export " + prefix)]
    kept.append(prefix + key)
    write_secret_text(env_path, "\n".join(kept) + "\n")
    _own(env_path)


def copy_profile_gateway_key(home: Path, profile: str, gateway_key: str) -> None:
    """Copy the existing gateway key when a profile ``.env`` does not have one.

    Does not create or replace a key. Captain profiles are not opened.
    """
    if _excluded(profile):
        return
    key = (gateway_key or "").strip()
    if not key or "\n" in key or "\r" in key:
        return
    root = assert_profile_home(home)
    folder = root / "profiles" / profile
    if not folder.is_dir():
        return
    env_path = folder / ".env"
    if read_env_value(env_path, GATEWAY_KEY_NAME):
        return
    ensure_profile_gateway_key(root, profile, key)
    if env_path.is_file():
        try:
            os.chown(env_path, 10000, 10000)
        except OSError:
            pass
        env_path.chmod(0o600)


PROFILE_ENV_KEYS = ("CIVITAI_API_KEY",)


def resolve_profile_env_key(home: Path, name: str) -> str:
    """Read one synced key from the process environment or the home env files."""
    if name not in PROFILE_ENV_KEYS:
        return ""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    root = home
    for path in (root / ".env", root / "secrets" / "hermes.env"):
        found = read_env_value(path, name)
        if found:
            return found
    return ""


def copy_profile_env_key(home: Path, profile: str, name: str, value: str) -> None:
    """Copy one existing key when the profile ``.env`` does not have it.

    Does not create or replace a key. Captain profiles are not opened.
    """
    if _excluded(profile) or name not in PROFILE_ENV_KEYS:
        return
    secret = (value or "").strip()
    if not secret or "\n" in secret or "\r" in secret:
        return
    root = assert_profile_home(home)
    folder = root / "profiles" / profile
    if not folder.is_dir():
        return
    config = folder / "config.yaml"
    if config.is_file() and secret in config.read_text(encoding="utf-8"):
        return
    env_path = folder / ".env"
    if read_env_value(env_path, name):
        return
    from hermes_swarm.secret_files import write_secret_text

    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    prefix = name + "="
    kept = [line for line in lines if not line.startswith(prefix) and not line.startswith("export " + prefix)]
    kept.append(prefix + secret)
    write_secret_text(env_path, "\n".join(kept) + "\n")
    if env_path.is_file():
        try:
            os.chown(env_path, 10000, 10000)
        except OSError:
            pass
        env_path.chmod(0o600)


def sync_profile_env_keys(home: Path) -> list[str]:
    """Copy missing profile env keys. Values are not logged."""
    root = assert_profile_home(home)
    profiles = root / "profiles"
    if not profiles.is_dir():
        return []
    names = []
    for path in sorted(profiles.iterdir()):
        if not path.is_dir() or not (path / "config.yaml").is_file() or _excluded(path.name):
            continue
        wrote = False
        for name in PROFILE_ENV_KEYS:
            secret = resolve_profile_env_key(root, name)
            if not secret:
                continue
            before = read_env_value(path / ".env", name)
            copy_profile_env_key(root, path.name, name, secret)
            if not before and read_env_value(path / ".env", name):
                wrote = True
        if wrote:
            names.append(path.name)
    return names


def sync_profile_gateway_keys(home: Path, gateway_key: str) -> list[str]:
    root = assert_profile_home(home)
    profiles = root / "profiles"
    if not profiles.is_dir():
        return []
    names = []
    for path in sorted(profiles.iterdir()):
        if not path.is_dir() or not (path / "config.yaml").is_file() or _excluded(path.name):
            continue
        ensure_profile_gateway_key(root, path.name, gateway_key)
        names.append(path.name)
    return names


def apply_installed_profiles(home: Path, api_key: str) -> list[str]:
    root = assert_profile_home(home)
    profiles = root / "profiles"
    if not profiles.is_dir():
        raise ProfileProviderError("profiles directory is missing")
    names = sorted(
        path.name
        for path in profiles.iterdir()
        if path.is_dir() and (path / "config.yaml").is_file() and not _excluded(path.name)
    )
    if not names:
        raise ProfileProviderError("no installed profiles")
    for name in names:
        ensure_profile_provider(root, name, api_key)
    return names


def probe_profile(folder: Path, *, opener: Callable, timeout: float = 30) -> dict[str, object]:
    """Call the profile's own model. Fail closed when the reply is missing."""
    name = folder.name
    config = (folder / "config.yaml").read_text(encoding="utf-8") if (folder / "config.yaml").is_file() else ""
    if "provider: deepseek" not in config or f"default: {ECONOMY_MODEL}" not in config:
        raise ProfileProviderError(f"{name} is not pinned to deepseek-flash")
    key = read_env_value(folder / ".env", KEY_NAME)
    if not key:
        raise ProfileProviderError(f"{name} has no provider key")
    payload = {
        "model": ECONOMY_MODEL,
        "messages": [{"role": "user", "content": "Reply with exactly the word pong."}],
        "max_tokens": 64,
    }
    request = Request(
        CHAT_URL,
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            raw = response.read().decode("utf-8", "replace")
    except Exception as exc:
        detail = str(exc)
        if key in detail:
            detail = "model request failed"
        raise ProfileProviderError(f"{name} could not reach the model: {detail[:160]}") from None
    if key in raw:
        raw = raw.replace(key, "")
    reply = _reply_text(raw)
    if status != 200 or not reply.strip():
        raise ProfileProviderError(f"{name} model status {status}")
    return {"profile": name, "ok": True, "model": ECONOMY_MODEL, "reply": reply.strip()[:80]}


def _reply_text(raw: str) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    return content if isinstance(content, str) else ""
