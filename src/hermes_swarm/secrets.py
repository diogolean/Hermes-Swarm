"""Three-environment secret policy.

Development values live in a gitignored ``.env`` or in Cursor Environment
Secrets. Staging and production values live in OCI Vault and are read on the
Oracle instance. This module names variables and reports which ones are
missing. It does not print values.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import yaml

from hermes_swarm.paths import repo_root
from hermes_swarm.providers import ProviderCatalogError, load_catalog
from hermes_swarm.router.config import ConfigError, load_settings

ENVIRONMENTS = ("development", "staging", "production")
RUNTIMES = ("cursor-cloud", "local", "oracle")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_KEY")
_SECRET_EXACT = {"API_KEY", "TOKEN", "SECRET", "PASSWORD"}
_FORBIDDEN_FIELDS = {"value", "secret", "password", "token", "credential"}
_TRUE = {"1", "true", "yes"}


class SecretError(ValueError):
    """A secret check failed. The message names variables, not values."""


class SecretBoundaryError(SecretError):
    """A runtime asked for an environment it is not allowed to load."""


class MissingSecretError(SecretError):
    """A required secret name is unset."""

    def __init__(self, names: list[str], environment: str, runtime: str, reason: str) -> None:
        shown = ", ".join(names)
        hint = _hint(names, environment, runtime)
        super().__init__(
            f"Missing secret {shown} for {environment} ({reason}). {hint} The value is not shown."
        )


class MissingSettingError(SecretError):
    """A required non-secret setting is unset."""

    def __init__(self, name: str, environment: str, reason: str) -> None:
        super().__init__(
            f"Missing setting {name} for {environment} ({reason}). This is an identifier or endpoint, not a secret value."
        )


@dataclass(frozen=True)
class Variable:
    name: str
    kind: str
    purpose: str
    environments: tuple[str, ...]
    required_in: tuple[str, ...]
    conditional: str
    sources: Mapping[str, str]
    permission: str
    vault: bool


@dataclass(frozen=True)
class SecretReport:
    environment: str
    runtime: str
    configured: tuple[str, ...]
    unset_optional: tuple[str, ...]


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    return upper in _SECRET_EXACT or upper.endswith(_SECRET_SUFFIXES)


def inventory_path() -> Path:
    return repo_root() / "secrets" / "inventory.yaml"


def load_inventory() -> tuple[Variable, ...]:
    path = inventory_path()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SecretError(f"secrets inventory not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise SecretError("secrets inventory is not valid YAML. Values are not part of the inventory.") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("variables"), list):
        raise SecretError("secrets inventory must contain a variables list")
    variables: list[Variable] = []
    for item in raw["variables"]:
        variables.append(_variable(item))
    if not variables:
        raise SecretError("secrets inventory is empty")
    return tuple(variables)


def provider_variables() -> tuple[Variable, ...]:
    """Credential names Hermes reads for each catalog provider. No values."""
    grouped: dict[str, list[str]] = {}
    kinds: dict[str, str] = {}
    for entry in load_catalog().providers:
        for name in entry.env_vars:
            kinds[name] = "secret" if is_secret_name(name) else "config"
            grouped.setdefault(name, []).append(entry.name)
    variables: list[Variable] = []
    for name in sorted(grouped):
        providers = ", ".join(sorted(set(grouped[name])))
        kind = kinds[name]
        purpose = (
            f"Credential Hermes reads when a slot uses {providers}."
            if kind == "secret"
            else f"Endpoint Hermes reads when a slot uses {providers}."
        )
        variables.append(
            Variable(
                name=name,
                kind=kind,
                purpose=purpose,
                environments=ENVIRONMENTS,
                required_in=(),
                conditional="selected-provider",
                sources=_sources(name),
                permission=(
                    "Read the matching secret-bundle for the selected environment. "
                    "Do not grant manage vaults."
                    if kind == "secret"
                    else "Not a secret. A staging or production override can live in the vault."
                ),
                vault=False,
            )
        )
    return tuple(variables)


def vault_names() -> tuple[str, ...]:
    return tuple(sorted(item.name for item in load_inventory() if item.vault))


def evaluate(process: Mapping[str, str] | None = None, env_file: Path | None = None) -> SecretReport:
    process = os.environ if process is None else process
    dotenv = _load_file(env_file)
    runtime = detect_runtime(process, dotenv)
    environment = _environment(process, dotenv)
    if runtime == "cursor-cloud" and environment in {"staging", "production"}:
        raise SecretBoundaryError(
            "Cursor Cloud only loads the development environment. "
            "Staging and production credentials stay in OCI Vault and are not copied here."
        )
    env = _merge(process, dotenv)
    configured: list[str] = []
    unset_optional: list[str] = []
    errors: list[SecretError] = []
    for variable in load_inventory():
        if variable.kind == "config" and not variable.conditional:
            continue
        present = bool((env.get(variable.name) or "").strip())
        needed, reason = _needed(variable, environment, env)
        if variable.kind == "config" and not needed:
            continue
        if needed and not present:
            if variable.kind == "secret":
                errors.append(MissingSecretError([variable.name], environment, runtime, reason))
            else:
                errors.append(MissingSettingError(variable.name, environment, reason))
            continue
        if variable.kind != "secret":
            continue
        if present:
            configured.append(variable.name)
        else:
            unset_optional.append(variable.name)
    errors.extend(_provider_requirements(env, environment, runtime, configured))
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise SecretError("\n".join(str(item) for item in errors))
    return SecretReport(
        environment=environment,
        runtime=runtime,
        configured=tuple(configured),
        unset_optional=tuple(unset_optional),
    )


def detect_runtime(process: Mapping[str, str], dotenv: Mapping[str, str]) -> str:
    explicit = (process.get("HERMES_SWARM_RUNTIME") or "").strip().lower()
    if explicit:
        _known_runtime(explicit)
        if explicit != "cursor-cloud" and _in_cursor_cloud(process):
            raise SecretBoundaryError(
                "Cursor Cloud cannot set HERMES_SWARM_RUNTIME to local or oracle. "
                "Production and staging secrets stay in OCI Vault."
            )
        return explicit
    if _in_cursor_cloud(process):
        return "cursor-cloud"
    filed = (dotenv.get("HERMES_SWARM_RUNTIME") or "").strip().lower()
    if filed:
        _known_runtime(filed)
        return filed
    return "local"


def configured_secret_values(process: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return configured secret strings so callers can redact them.

    The caller must not write the returned strings anywhere except into a
    redaction function.
    """
    process = os.environ if process is None else process
    found: list[str] = []
    sources = [process]
    path = repo_root() / ".env"
    if path.is_file():
        try:
            sources.append(parse_env_file(path.read_text(encoding="utf-8")))
        except (OSError, SecretError):
            pass
    for source in sources:
        for name, value in source.items():
            if value and is_secret_name(name):
                found.append(value)
    return tuple(found)


def parse_env_file(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if "=" not in stripped:
            raise SecretError("An env file line is missing '='. The line was not printed.")
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not _NAME.match(key):
            raise SecretError("An env file name is not a valid environment variable. The line was not printed.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def secret_availability(name: str, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Report whether a named secret is injected. The value is not returned."""
    source = os.environ if env is None else env
    if not _NAME.match(name):
        raise SecretError("secret availability requires an environment variable name")
    raw = source.get(name)
    injected = {
        part.strip()
        for part in (source.get("CLOUD_AGENT_INJECTED_SECRET_NAMES") or "").split(",")
        if part.strip()
    }
    present = bool(raw and str(raw).strip())
    return {
        "name": name,
        "present": present,
        "injected": name in injected,
        "source": "process-environment" if present else "unset",
    }


def format_inventory() -> str:
    lines = [
        "name\tkind\tenvironments\trequirement\tpermission",
    ]
    for variable in (*load_inventory(), *provider_variables()):
        requirement = variable.conditional or ",".join(variable.required_in) or "optional"
        lines.append(
            "\t".join(
                (
                    variable.name,
                    variable.kind,
                    ",".join(variable.environments),
                    requirement,
                    variable.permission,
                )
            )
        )
    return "\n".join(lines) + "\n"


def render_env_example() -> str:
    header = """# Hermes Swarm environment template.
# Copy to .env for local development. Compose on a server uses secrets/hermes.env.
# Both copies are gitignored. Never commit them.
#
# HERMES_SWARM_ENV is development, staging, or production. Each environment has
# its own credentials. Do not reuse a production value in development or staging.
# HERMES_SWARM_RUNTIME is local, cursor-cloud, or oracle. Cursor Cloud loads
# development only and refuses staging and production.
#
# Secret assignments below are empty on purpose. Fill them later, outside git.
# The procedure is docs/secrets.md. Do not invent model ids.

HERMES_SWARM_ENV=development
HERMES_SWARM_RUNTIME=

ROUTING_MODE=auto

# Verified with GET https://api.deepseek.com/models on 2026-12-05.
# deepseek-flash accepts text and image and is the economy and specialist slot.
# deepseek-v4-pro accepts text and is the strong slot and the escalation target.
# Leave FALLBACK empty until that provider has been tested. Do not invent model ids.
ECONOMY_PROVIDER=deepseek
ECONOMY_MODEL=deepseek-flash
STRONG_PROVIDER=deepseek
STRONG_MODEL=deepseek-v4-pro
SPECIALIST_PROVIDER=deepseek
SPECIALIST_MODEL=deepseek-flash
FALLBACK_PROVIDER=
FALLBACK_MODEL=
DEEPSEEK_THINKING=disabled
HERMES_SWARM_APPLY_DEEPSEEK_DEFAULTS=

# Used only when a slot provider is the Hermes `custom` provider.
OPENAI_COMPATIBLE_BASE_URL=
OPENAI_COMPATIBLE_API_KEY=

ROUTER_MAX_ESCALATIONS=1
ROUTER_ESCALATE_ON_TECHNICAL=false
ROUTER_LOG_PATH=

# Leave the API server off until a development key is set.
API_SERVER_ENABLED=false
API_SERVER_KEY=

# Civitai orchestration token. Empty in git. Never commit a real token.
CIVITAI_API_KEY=

# Phase 1 channels. Empty until the matching Cursor secrets exist.
# Hermes reads TELEGRAM_ALLOWED_USERS. The Cursor secret name is TELEGRAM_ALLOWED_USER_IDS.
TELEGRAM_BOT_TOKEN=
TELEGRAM_ALLOWED_USER_IDS=
TELEGRAM_CHAT_ID=
TS_AUTHKEY=

HERMES_API_PORT=8642
HERMES_DASHBOARD_PORT=9119
HERMES_UID=10000
HERMES_GID=10000
HERMES_MEMORY_LIMIT=2g
HERMES_CPU_LIMIT=1.0

HERMES_SWARM_DOMAIN=
EDGE_HTTP_PORT=8080
EDGE_HTTPS_PORT=8443
EDGE_MEMORY_LIMIT=256m
EDGE_CPU_LIMIT=0.5

# Optional profile model injected at render time. Empty means the profile has no model.
HERMES_SWARM_PROFILE_MODEL_PROVIDER=
HERMES_SWARM_PROFILE_MODEL=

# Oracle identifiers. Required only for staging and production vault fetch.
# These are OCIDs, not secret values. Leave them empty in development.
OCI_VAULT_ID=
OCI_COMPARTMENT_ID=
HERMES_SWARM_ENV_FILE=
HERMES_SWARM_PROVIDER_SECRETS=

# Opt-in switches. Leave unset. Setting one does not grant a credential.
HERMES_SWARM_ALLOW_SECRET_FETCH=
HERMES_SWARM_ALLOW_DEPLOY=
HERMES_SWARM_ALLOW_RESTORE=
HERMES_SWARM_INSTALL_PROFILES=
HERMES_SWARM_INSTALL_RUNTIME=
HERMES_SWARM_REQUIRE_RUNTIME=

# Conexões. Empty until the matching Cursor secrets exist.
# Google is one Desktop OAuth client. Telegram personal is the userbot, not the bot token.
# GitHub is a fine-grained PAT. Remote MCP uses OAuth dynamic registration.
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=

# HERDZ panel sign-in (Web client). Empty id or secret hides Sign in with Google.
# HERDZ_ALLOWED_EMAILS is a comma-separated list. Empty means diogolean@gmail.com.
HERDZ_GOOGLE_CLIENT_ID=
HERDZ_GOOGLE_CLIENT_SECRET=
HERDZ_ALLOWED_EMAILS=
TELEGRAM_API_ID=
TELEGRAM_API_HASH=
TELEGRAM_PHONE=
GITHUB_PAT=

# UI reverse vision. Empty until the Google AI Studio free-tier key exists.
GEMINI_API_KEY=

# Provider credentials from runtime/providers.json.
# Set only the variables for the provider you select. Each environment has its own value.
# Staging and production copies live in OCI Vault as <environment>-<NAME>.
"""
    lines = [header.rstrip(), ""]
    for variable in provider_variables():
        lines.append(f"{variable.name}=")
    lines.append("")
    return "\n".join(lines)


def _variable(item: object) -> Variable:
    if not isinstance(item, dict):
        raise SecretError("a secrets inventory entry is not a mapping")
    forbidden = _FORBIDDEN_FIELDS.intersection(item)
    if forbidden:
        raise SecretError("a secrets inventory entry contains a value field. The inventory stores names only.")
    name = str(item.get("name") or "")
    if not _NAME.match(name):
        raise SecretError("a secrets inventory entry has an invalid variable name")
    kind = str(item.get("kind") or "")
    if kind not in {"config", "secret", "identifier"}:
        raise SecretError(f"{name} has an invalid kind")
    environments = tuple(str(value) for value in item.get("environments") or ())
    if not environments or any(value not in ENVIRONMENTS for value in environments):
        raise SecretError(f"{name} has an invalid environments list")
    required = tuple(str(value) for value in item.get("required_in") or ())
    if any(value not in ENVIRONMENTS for value in required):
        raise SecretError(f"{name} has an invalid required_in list")
    sources = item.get("sources") or {}
    if not isinstance(sources, dict):
        raise SecretError(f"{name} sources must be a mapping of environment to source name")
    return Variable(
        name=name,
        kind=kind,
        purpose=str(item.get("purpose") or ""),
        environments=environments,
        required_in=required,
        conditional=str(item.get("conditional") or ""),
        sources={str(key): str(value) for key, value in sources.items()},
        permission=str(item.get("permission") or ""),
        vault=bool(item.get("vault", False)),
    )


def _sources(name: str) -> dict[str, str]:
    return {
        "development": "gitignored .env or a Cursor Environment Secret",
        "staging": f"OCI Vault secret staging-{name}",
        "production": f"OCI Vault secret production-{name}",
    }


def _hint(names: list[str], environment: str, runtime: str) -> str:
    if runtime == "local":
        return "Add the name to the gitignored .env file. Use a development value, not a staging or production value."
    if runtime == "cursor-cloud":
        return (
            "Create a Cursor Environment Secret for this name only when a development integration needs it. "
            "Do not use a staging or production value."
        )
    prefixed = ", ".join(f"{environment}-{name}" for name in names)
    return f"Create OCI Vault secret {prefixed} and fetch it with the instance principal."


def _load_file(env_file: Path | None) -> dict[str, str]:
    path = env_file if env_file is not None else repo_root() / ".env"
    if not path.is_file():
        return {}
    return parse_env_file(path.read_text(encoding="utf-8"))


def _merge(process: Mapping[str, str], dotenv: Mapping[str, str]) -> dict[str, str]:
    merged = dict(dotenv)
    for key, value in process.items():
        if value != "":
            merged[key] = value
    return merged


def _environment(process: Mapping[str, str], dotenv: Mapping[str, str]) -> str:
    raw = (process.get("HERMES_SWARM_ENV") or dotenv.get("HERMES_SWARM_ENV") or "development").strip().lower()
    if raw not in ENVIRONMENTS:
        raise SecretError("HERMES_SWARM_ENV must be development, staging, or production.")
    return raw


def _known_runtime(value: str) -> None:
    if value not in RUNTIMES:
        raise SecretError("HERMES_SWARM_RUNTIME must be cursor-cloud, local, or oracle.")


def _in_cursor_cloud(process: Mapping[str, str]) -> bool:
    return (process.get("CURSOR_AGENT") or "").strip() not in {"", "0"}


def _needed(variable: Variable, environment: str, env: Mapping[str, str]) -> tuple[bool, str]:
    if variable.conditional == "api-enabled" and (env.get("API_SERVER_ENABLED") or "").strip().lower() in _TRUE:
        return True, "API_SERVER_ENABLED is true"
    if variable.conditional == "custom-endpoint" and _uses_custom(env):
        return True, "a slot uses the custom provider"
    if environment in variable.required_in:
        return True, "required in this environment"
    return False, ""


def _uses_custom(env: Mapping[str, str]) -> bool:
    for slot in ("ECONOMY", "STRONG", "SPECIALIST"):
        if (env.get(f"{slot}_PROVIDER") or "").strip().lower() == "custom":
            return True
    return False


def _provider_requirements(
    env: Mapping[str, str],
    environment: str,
    runtime: str,
    configured: list[str],
) -> list[SecretError]:
    errors: list[SecretError] = []
    slot_names = ("ECONOMY", "STRONG", "SPECIALIST")
    explicit = any(
        (env.get(f"{name}_PROVIDER") or "").strip() or (env.get(f"{name}_MODEL") or "").strip()
        for name in slot_names
    )
    if explicit:
        selected_slots = [
            (name.lower(), (env.get(f"{name}_PROVIDER") or "").strip()) for name in slot_names
        ]
    else:
        try:
            settings = load_settings(dict(env))
        except ConfigError as exc:
            return [SecretError(str(exc))]
        selected_slots = [
            ("economy", settings.economy.provider),
            ("strong", settings.strong.provider),
            ("specialist", settings.specialist.provider),
        ]
    seen: set[str] = set()
    for slot, provider_name in selected_slots:
        if not provider_name or provider_name.lower() == "custom":
            continue
        try:
            entry = load_catalog().resolve(provider_name)
        except ProviderCatalogError as exc:
            errors.append(SecretError(str(exc)))
            continue
        if entry.name in seen:
            continue
        seen.add(entry.name)
        secret_vars = [name for name in entry.env_vars if is_secret_name(name)]
        if not secret_vars:
            continue
        present = [name for name in secret_vars if (env.get(name) or "").strip()]
        if present:
            configured.extend(present)
            continue
        errors.append(
            MissingSecretError(
                secret_vars,
                environment,
                runtime,
                f"the {slot} slot uses provider {entry.name}",
            )
        )
    return errors
