"""Panel access to the council runner shipped with the swarm-bot plugin."""

from __future__ import annotations

import importlib.util
import urllib.request
from pathlib import Path

from hermes_swarm.dsml import plugin_dsml_path


def _module():
    path = plugin_dsml_path().with_name("council.py")
    spec = importlib.util.spec_from_file_location("herdz_council", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_council = _module()

CouncilError = _council.CouncilError
default_judge = _council.default_judge
default_members = _council.default_members
load_council = _council.load_council
load_presets = _council.load_presets
marker = _council.marker
parse_council_prompt = _council.parse_council_prompt
run_council = _council.run_council
save_council = _council.save_council
save_preset = _council.save_preset
usable_models = _council.usable_models


_PROVIDER_ENV = {
    "deepseek": ("DEEPSEEK_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY"),
    "deepinfra": ("DEEPINFRA_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
}


def _env_file_status(home) -> dict[str, str]:
    """Presence only. Values are never stored.

    The panel runs as root and reads ``<home>/.env`` (on the host,
    ``/srv/hermes/.env``, often mode 0600). An uncommented assignment wins.
    A commented name stays off even if the process environment has it.
    """
    import os
    import re

    status: dict[str, str] = {}
    files: list[Path] = []
    if home is not None:
        for candidate in (home / ".env", home / "secrets" / "hermes.env"):
            if candidate.is_file():
                files.append(candidate)
        secrets = home / "secrets"
        if secrets.is_dir():
            files.extend(sorted(path for path in secrets.glob("*.env") if path.is_file()))
        profiles = home / "profiles"
        if profiles.is_dir():
            files.extend(sorted(path for path in profiles.glob("*/.env") if path.is_file()))
    name_re = re.compile(r"^[A-Z][A-Z0-9_]*$")
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            raw = line.strip()
            commented = raw.startswith("#")
            if commented:
                raw = raw.lstrip("#").strip()
            if raw.lower().startswith("export "):
                raw = raw[7:].strip()
            if "=" not in raw:
                continue
            name, value = raw.split("=", 1)
            name = name.strip()
            if not name_re.fullmatch(name):
                continue
            if commented:
                status.setdefault(name, "commented")
            elif value.strip().strip("'\""):
                status[name] = "set"
            else:
                status.setdefault(name, "empty")
    for names in _PROVIDER_ENV.values():
        for name in names:
            if name in status:
                continue
            if os.environ.get(name, "").strip():
                status[name] = "set"
    return status


def connected_providers(home) -> list[str]:
    from hermes_swarm.model_catalog import PROVIDERS

    status = _env_file_status(home)
    found = []
    for name, spec in PROVIDERS.items():
        if spec.get("kind") != "chat":
            continue
        keys = _PROVIDER_ENV.get(name, (str(spec.get("env") or ""),))
        if any(status.get(key) == "set" for key in keys if key):
            found.append(name)
    return found


def models_for(home) -> list[dict]:
    return usable_models(set(connected_providers(home)))


def panel_complete(home, provider: str, model: str, messages: list[dict[str, str]]) -> dict:
    """One direct call with a key this install already has. The key is not returned."""
    from hermes_swarm.model_catalog import CatalogError, complete_direct, read_provider_key

    key = read_provider_key(home, provider)
    if not key:
        return {"text": "", "error": "not connected", "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}
    runtime: dict[str, str] = {"provider": provider, "model": model}
    try:
        text = complete_direct(provider, model, messages, key, opener=urllib.request.urlopen, runtime=runtime)
    except CatalogError as exc:
        message = str(exc).replace(key, "")
        return {"text": "", "error": message[:160] or "provider request failed", "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}
    return {
        "text": text,
        "error": "",
        "prompt_tokens": int(runtime.get("prompt_tokens") or 0),
        "completion_tokens": int(runtime.get("completion_tokens") or 0),
        "cost": str(runtime.get("cost") or ""),
    }
