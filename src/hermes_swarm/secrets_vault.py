"""Write-only HERDZ secrets vault with hot-reload into the running process.

Plaintext values are stored on disk and in ``os.environ``. API views never
return the secret itself.
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

CATALOG: tuple[tuple[str, str], ...] = (
    ("META_ACCESS_TOKEN", "Meta Ads"),
    ("META_TOKEN_CY", "Meta Ads"),
    ("META_SYSTEM_TOKEN_LOVEZ", "Meta Ads"),
    ("META_ACCESS_TOKEN_CHLOE", "Meta Ads"),
    ("META_APP_SECRET_1459392129680454", "Meta Ads"),
    ("RUNPOD_API_KEY", "Cloud & GPU"),
    ("CIVITAI_API_KEY", "Cloud & GPU"),
    ("CLOUDFLARE_API_TOKEN", "Cloud & GPU"),
    ("DEEPSEEK_API_KEY", "AI Providers"),
    ("GEMINI_API_KEY", "AI Providers"),
    ("OPENAI_API_KEY", "AI Providers"),
    ("TELEGRAM_BOT_TOKEN", "Channels"),
    ("GITHUB_PAT", "Channels"),
)
CATALOG_GROUPS = {name: group for name, group in CATALOG}


class VaultError(ValueError):
    """A vault operation cannot be completed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def vault_dir(home: Path | None = None) -> Path:
    override = os.environ.get("HERDZ_SECRETS_VAULT", "").strip()
    if override:
        path = Path(override).expanduser()
        return path.parent if path.suffix else path
    if home is not None:
        return Path(home) / "secrets"
    swarm_home = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm_home:
        return Path(swarm_home) / "secrets"
    return Path("/srv/hermes/secrets")


def vault_path(home: Path | None = None) -> Path:
    override = os.environ.get("HERDZ_SECRETS_VAULT", "").strip()
    if override:
        path = Path(override).expanduser()
        return path if path.suffix else path / "vault.env"
    return vault_dir(home) / "vault.env"


def meta_path(home: Path | None = None) -> Path:
    return vault_path(home).with_name("vault.meta.json")


def _ensure_dir(home: Path | None = None) -> Path:
    folder = vault_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        folder.chmod(0o700)
    except OSError:
        pass
    return folder


def _parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        name = key.strip()
        if NAME_RE.match(name):
            values[name] = value.strip().strip("'\"")
    return values


def _load_meta(home: Path | None = None) -> dict[str, str]:
    path = meta_path(home)
    if not path.is_file():
        return {}
    try:
        import json

        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    stamps = raw.get("updated_at") if isinstance(raw.get("updated_at"), dict) else raw
    return {str(key): str(value) for key, value in stamps.items() if isinstance(value, str)}


def _save_meta(home: Path | None, stamps: dict[str, str]) -> None:
    import json

    _ensure_dir(home)
    path = meta_path(home)
    payload = json.dumps({"updated_at": stamps}, indent=2) + "\n"
    _atomic_write(path, payload.encode("utf-8"), 0o600)


def _atomic_write(path: Path, payload: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".vault-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_vault(home: Path | None = None) -> dict[str, str]:
    return _parse_env(vault_path(home))


def apply_to_environ(home: Path | None = None) -> dict[str, str]:
    values = load_vault(home)
    for name, value in values.items():
        if value:
            os.environ[name] = value
    return values


def validate_name(name: str) -> str:
    clean = (name or "").strip()
    if not NAME_RE.match(clean):
        raise VaultError("secret name must be UPPER_SNAKE_CASE")
    return clean


def group_for(name: str) -> str:
    return CATALOG_GROUPS.get(name, "Custom")


def mask_tail(value: str) -> str:
    text = value or ""
    if not text:
        return ""
    if len(text) >= 8:
        return "••••" + text[-4:]
    return "••••"


def _env_file_value(name: str, home: Path | None) -> str:
    candidates: list[Path] = []
    if home is not None:
        candidates.extend([Path(home) / ".env", Path(home) / "secrets" / "hermes.env"])
    swarm_home = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm_home:
        candidates.append(Path(swarm_home) / ".env")
    candidates.append(Path("/srv/hermes/.env"))
    for path in candidates:
        found = _parse_env(path).get(name, "")
        if found:
            return found
    return ""


def lookup_secret(name: str, home: Path | None = None) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    vault = load_vault(home).get(clean, "").strip()
    if vault:
        return vault
    current = os.environ.get(clean, "").strip()
    if current:
        return current
    return _env_file_value(clean, home)


def secret_source(name: str, home: Path | None = None) -> str:
    if load_vault(home).get(name, "").strip():
        return "vault"
    if os.environ.get(name, "").strip() or _env_file_value(name, home):
        return "env"
    return "missing"


def public_row(name: str, home: Path | None = None) -> dict[str, Any]:
    value = lookup_secret(name, home)
    source = secret_source(name, home)
    stamps = _load_meta(home)
    return {
        "name": name,
        "group": group_for(name),
        "configured": bool(value),
        "source": source,
        "masked_tail": mask_tail(value) if value else "",
        "updated_at": stamps.get(name, ""),
    }


def list_secrets(home: Path | None = None) -> dict[str, Any]:
    apply_to_environ(home)
    names = [name for name, _group in CATALOG]
    for name in sorted(load_vault(home)):
        if name not in names:
            names.append(name)
    rows = [public_row(name, home) for name in names]
    return {"secrets": rows, "groups": ["Meta Ads", "Cloud & GPU", "AI Providers", "Channels", "Custom"]}


def save_secret(name: str, value: str, home: Path | None = None) -> dict[str, Any]:
    clean = validate_name(name)
    secret = (value or "").strip()
    if not secret:
        raise VaultError("secret value is required")
    if "\n" in secret or "\r" in secret:
        raise VaultError("secret value cannot contain newlines")
    _ensure_dir(home)
    values = load_vault(home)
    values[clean] = secret
    lines = ["# HERDZ secrets vault. Values stay on the host.\n"]
    for key in sorted(values):
        lines.append(f"{key}={values[key]}\n")
    _atomic_write(vault_path(home), "".join(lines).encode("utf-8"), 0o600)
    os.environ[clean] = secret
    stamps = _load_meta(home)
    stamps[clean] = utc_now()
    _save_meta(home, stamps)
    return public_row(clean, home)


def delete_secret(name: str, home: Path | None = None) -> dict[str, Any]:
    clean = validate_name(name)
    values = load_vault(home)
    values.pop(clean, None)
    _ensure_dir(home)
    lines = ["# HERDZ secrets vault. Values stay on the host.\n"]
    for key in sorted(values):
        lines.append(f"{key}={values[key]}\n")
    _atomic_write(vault_path(home), "".join(lines).encode("utf-8"), 0o600)
    os.environ.pop(clean, None)
    stamps = _load_meta(home)
    stamps.pop(clean, None)
    stamps[clean] = utc_now()
    _save_meta(home, stamps)
    return public_row(clean, home)
