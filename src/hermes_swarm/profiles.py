"""Load and render Hermes profile distributions shipped in this repository."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

from hermes_swarm.paths import profiles_dir, state_dir
from hermes_swarm.router.config import RouterSettings

REQUIRED_FILES = (
    "distribution.yaml",
    "SOUL.md",
    "config.yaml",
    "mcp.json",
    "README.md",
    "routing.yaml",
)
PROFILE_NAMES = ("automation", "civitai-expert", "developer", "general", "media", "paid-media-expert", "research", "runpod-expert", "ui-reverse")
_BIASES = frozenset({"", "economy", "strong", "specialist"})


class ProfileError(ValueError):
    """A shipped profile is incomplete or inconsistent."""


@dataclass(frozen=True)
class Profile:
    name: str
    version: str
    description: str
    hermes_requires: str
    economy_bias: str
    root: Path


def iter_profiles(root: Path | None = None) -> list[Profile]:
    base = root or profiles_dir()
    found: list[Profile] = []
    if not base.is_dir():
        raise ProfileError(f"profiles directory not found: {base}")
    names = sorted(path.name for path in base.iterdir() if path.is_dir())
    if tuple(names) != PROFILE_NAMES:
        raise ProfileError(f"expected profiles {PROFILE_NAMES}, found {names}")
    for name in names:
        found.append(load_profile(base / name))
    return found


def load_profile(path: Path) -> Profile:
    missing = [name for name in REQUIRED_FILES if not (path / name).is_file()]
    if missing:
        raise ProfileError(f"{path.name} is missing {', '.join(missing)}")
    manifest = yaml.safe_load((path / "distribution.yaml").read_text(encoding="utf-8")) or {}
    routing = yaml.safe_load((path / "routing.yaml").read_text(encoding="utf-8")) or {}
    if not isinstance(manifest, dict) or not isinstance(routing, dict):
        raise ProfileError(f"{path.name} manifest or routing file is not a mapping")
    name = str(manifest.get("name") or "").strip()
    if name != path.name:
        raise ProfileError(f"{path.name} distribution name is {name!r}")
    bias = str(routing.get("economy_bias") or "").strip()
    if bias not in _BIASES:
        raise ProfileError(f"{name} economy_bias must be economy, strong, or specialist")
    mcp = json.loads((path / "mcp.json").read_text(encoding="utf-8"))
    if not isinstance(mcp, dict) or "mcpServers" not in mcp:
        raise ProfileError(f"{name} mcp.json must contain mcpServers")
    config = yaml.safe_load((path / "config.yaml").read_text(encoding="utf-8")) or {}
    if not isinstance(config, dict):
        raise ProfileError(f"{name} config.yaml is not a mapping")
    if "model" in config:
        raise ProfileError(f"{name} config.yaml must not pin a model; the router renders it")
    skill_root = path / "skills"
    skills = list(skill_root.glob("*/SKILL.md")) if skill_root.is_dir() else []
    if not skills:
        raise ProfileError(f"{name} has no skills")
    return Profile(
        name=name,
        version=str(manifest.get("version") or ""),
        description=str(manifest.get("description") or ""),
        hermes_requires=str(manifest.get("hermes_requires") or ""),
        economy_bias=bias,
        root=path,
    )


def render_profiles(settings: RouterSettings, *, destination: Path | None = None) -> Path:
    """Copy distributions and, when a slot is configured, write its model section.

    API keys are never written. Unconfigured slots leave the model section out.
    """
    target = destination or (state_dir() / "rendered-profiles")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for profile in iter_profiles():
        dest = target / profile.name
        shutil.copytree(
            profile.root,
            dest,
            ignore=shutil.ignore_patterns(".gitignore"),
        )
        _apply_model(dest / "config.yaml", profile, settings)
    return target


def _apply_model(config_path: Path, profile: Profile, settings: RouterSettings) -> None:
    slot_name = profile.economy_bias or "economy"
    slot = settings.slot(slot_name)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not slot.configured:
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        return
    model: dict[str, str] = {"provider": slot.provider, "default": slot.model}
    if slot.provider == "custom":
        if not settings.openai_compatible_base_url:
            raise ProfileError("custom slot requires OPENAI_COMPATIBLE_BASE_URL")
        model["base_url"] = settings.openai_compatible_base_url
    config["model"] = model
    header = (
        "# Rendered by hermes-swarm. Do not commit this file.\n"
        "# The model id came from the operator environment, not from this repository.\n"
    )
    config_path.write_text(header + yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
