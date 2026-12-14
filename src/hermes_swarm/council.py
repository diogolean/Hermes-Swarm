"""Panel access to the council runner shipped with the swarm-bot plugin."""

from __future__ import annotations

import importlib.util
import urllib.request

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


def connected_providers(home) -> list[str]:
    from hermes_swarm.model_catalog import PROVIDERS, read_provider_key

    found = []
    for name, spec in PROVIDERS.items():
        if spec.get("kind") != "chat":
            continue
        if read_provider_key(home, name):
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
