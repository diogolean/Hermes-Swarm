"""Repository path resolution that still works from a source checkout."""

from __future__ import annotations

import os
from pathlib import Path


def repo_root() -> Path:
    """Return the Master Hermes checkout.

    ``MASTER_HERMES_ROOT`` wins. Otherwise walk parents looking for the
    provider catalog that ships with this repository. The installed package
    location is not assumed to be the checkout.
    """
    override = os.environ.get("MASTER_HERMES_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    here = Path(__file__).resolve()
    for candidate in (here, *here.parents):
        if (candidate / "runtime" / "providers.json").is_file() and (
            candidate / "pyproject.toml"
        ).is_file():
            return candidate
    return Path.cwd().resolve()


def providers_catalog_path() -> Path:
    return repo_root() / "runtime" / "providers.json"


def profiles_dir() -> Path:
    return repo_root() / "profiles"


def state_dir() -> Path:
    override = os.environ.get("MASTER_HERMES_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return repo_root() / "var"
