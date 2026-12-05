"""Hermes provider catalog.

The catalog is a snapshot of provider ids from the verified Hermes Agent
install. It does not contain model ids. Hermes resolves models from the
configured provider at runtime.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache

from master_hermes.paths import providers_catalog_path


class ProviderCatalogError(ValueError):
    """The provider catalog is missing or a name is not in it."""


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    display_name: str
    aliases: tuple[str, ...]
    env_vars: tuple[str, ...]


@dataclass(frozen=True)
class ProviderCatalog:
    hermes_version: str
    providers: tuple[ProviderEntry, ...]

    def resolve(self, name: str) -> ProviderEntry:
        key = (name or "").strip().lower()
        if not key:
            raise ProviderCatalogError("provider name is empty")
        for entry in self.providers:
            if entry.name == key or key in entry.aliases:
                return entry
        raise ProviderCatalogError(
            f"provider {name!r} is not in the Hermes {self.hermes_version} catalog"
        )


@lru_cache(maxsize=1)
def load_catalog() -> ProviderCatalog:
    path = providers_catalog_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProviderCatalogError(f"provider catalog not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ProviderCatalogError(f"provider catalog is not valid JSON: {path}") from exc
    entries: list[ProviderEntry] = []
    for item in raw.get("providers") or []:
        if not isinstance(item, dict) or not item.get("name"):
            raise ProviderCatalogError("provider catalog entry is missing name")
        entries.append(
            ProviderEntry(
                name=str(item["name"]).strip().lower(),
                display_name=str(item.get("display_name") or ""),
                aliases=tuple(
                    str(alias).strip().lower()
                    for alias in (item.get("aliases") or [])
                    if str(alias).strip()
                ),
                env_vars=tuple(str(env) for env in (item.get("env_vars") or [])),
            )
        )
    if not entries:
        raise ProviderCatalogError("provider catalog is empty")
    return ProviderCatalog(
        hermes_version=str(raw.get("hermes_version") or ""),
        providers=tuple(entries),
    )
