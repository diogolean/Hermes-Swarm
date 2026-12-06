"""Local readiness checks. These do not contact a model provider."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass

from hermes_swarm.paths import repo_root
from hermes_swarm.profiles import ProfileError, iter_profiles
from hermes_swarm.providers import ProviderCatalogError, load_catalog
from hermes_swarm.redact import redact
from hermes_swarm.router.config import ConfigError, load_settings
from hermes_swarm.secrets import SecretError, configured_secret_values, evaluate


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def run_checks() -> list[Check]:
    checks: list[Check] = []
    checks.append(_catalog())
    checks.append(_profiles())
    checks.append(_router())
    checks.append(_hermes())
    checks.append(_gitignore())
    checks.append(_no_env_file())
    checks.append(_secrets())
    return checks


def _catalog() -> Check:
    try:
        catalog = load_catalog()
    except ProviderCatalogError as exc:
        return Check("provider-catalog", False, str(exc))
    return Check(
        "provider-catalog",
        True,
        f"{len(catalog.providers)} providers from Hermes {catalog.hermes_version}",
    )


def _profiles() -> Check:
    try:
        profiles = iter_profiles()
    except ProfileError as exc:
        return Check("profiles", False, str(exc))
    names = ", ".join(profile.name for profile in profiles)
    return Check("profiles", True, names)


def _router() -> Check:
    try:
        settings = load_settings()
    except ConfigError as exc:
        return Check("router-config", False, str(exc))
    configured = [
        slot.name
        for slot in (settings.economy, settings.strong, settings.specialist)
        if slot.configured
    ]
    detail = f"mode={settings.mode.value}; configured={configured or 'none'}"
    return Check("router-config", True, detail)


def _hermes() -> Check:
    binary = shutil.which("hermes")
    if not binary:
        return Check("hermes-cli", False, "hermes is not on PATH")
    try:
        completed = subprocess.run(
            [binary, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("hermes-cli", False, str(exc))
    line = (completed.stdout or completed.stderr or "").strip().splitlines()
    text = line[0] if line else f"exit {completed.returncode}"
    pin = (repo_root() / "runtime" / "PIN").read_text(encoding="utf-8")
    expected = ""
    for raw in pin.splitlines():
        if raw.startswith("version:"):
            expected = raw.split(":", 1)[1].strip()
    ok = completed.returncode == 0 and (not expected or expected in text)
    detail = text if ok else f"{text}; expected version {expected or 'unknown'}"
    return Check("hermes-cli", ok, detail)


def _gitignore() -> Check:
    text = (repo_root() / ".gitignore").read_text(encoding="utf-8")
    required = (".env", "*.pem", "var/", "secrets/")
    missing = [item for item in required if item not in text]
    if missing:
        return Check("gitignore", False, f"missing {', '.join(missing)}")
    return Check("gitignore", True, "secret and state paths are ignored")


def _secrets() -> Check:
    try:
        report = evaluate()
    except SecretError as exc:
        return Check("secrets", False, redact(str(exc), extra=configured_secret_values()))
    return Check(
        "secrets",
        True,
        f"runtime={report.runtime} environment={report.environment} "
        f"configured={len(report.configured)} optional-unset={len(report.unset_optional)}",
    )


def _no_env_file() -> Check:
    env_file = repo_root() / ".env"
    if env_file.exists():
        return Check("no-dotenv", False, ".env exists in the checkout; do not commit it")
    return Check("no-dotenv", True, "no .env file in the checkout")
