"""Router settings loaded from the process environment.

Model ids are operator-supplied strings. This module never fills in a model
id or a provider endpoint of its own.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum

from master_hermes.paths import state_dir
from master_hermes.providers import ProviderCatalogError, load_catalog

# A mis-set retry budget cannot turn a failure into an unbounded loop.
MAX_ESCALATION_CEILING = 3


class ConfigError(ValueError):
    """Routing configuration is present but not usable."""


class RoutingMode(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"


@dataclass(frozen=True)
class ModelSlot:
    name: str
    provider: str
    model: str

    @property
    def configured(self) -> bool:
        return bool(self.provider and self.model)


@dataclass(frozen=True)
class RouterSettings:
    mode: RoutingMode
    economy: ModelSlot
    strong: ModelSlot
    specialist: ModelSlot
    openai_compatible_base_url: str
    api_key_configured: bool
    max_escalations: int
    escalate_on_technical: bool
    log_path: str

    def slot(self, name: str) -> ModelSlot:
        try:
            return {
                "economy": self.economy,
                "strong": self.strong,
                "specialist": self.specialist,
            }[name]
        except KeyError as exc:
            raise ConfigError(
                "slot must be economy, strong, or specialist"
            ) from exc


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _slot(env: dict[str, str], name: str, provider_key: str, model_key: str) -> ModelSlot:
    provider = _clean(env.get(provider_key))
    model = _clean(env.get(model_key))
    if "\n" in provider or "\n" in model or "${" in provider or "${" in model:
        raise ConfigError(f"{name} provider/model contains a forbidden character")
    if len(provider) > 80 or len(model) > 200:
        raise ConfigError(f"{name} provider/model is too long")
    if provider:
        try:
            provider = load_catalog().resolve(provider).name
        except ProviderCatalogError as exc:
            raise ConfigError(str(exc)) from exc
    if bool(provider) != bool(model):
        raise ConfigError(f"{name} requires both provider and model, or neither")
    return ModelSlot(name=name, provider=provider, model=model)


def _base_url(value: str) -> str:
    url = _clean(value).rstrip("/")
    if not url:
        return ""
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ConfigError("OPENAI_COMPATIBLE_BASE_URL must be an http(s) URL")
    if any(token in url for token in (" ", "\n", "${", "@", "key=", "api_key=")):
        raise ConfigError("OPENAI_COMPATIBLE_BASE_URL must not embed a credential")
    return url


def load_settings(env: dict[str, str] | None = None) -> RouterSettings:
    source = os.environ if env is None else env
    mode_raw = _clean(source.get("ROUTING_MODE")) or RoutingMode.AUTO.value
    try:
        mode = RoutingMode(mode_raw.lower())
    except ValueError as exc:
        raise ConfigError("ROUTING_MODE must be auto or manual") from exc

    raw_budget = _clean(source.get("ROUTER_MAX_ESCALATIONS")) or "1"
    try:
        budget = int(raw_budget)
    except ValueError as exc:
        raise ConfigError("ROUTER_MAX_ESCALATIONS must be an integer") from exc
    if budget < 0 or budget > MAX_ESCALATION_CEILING:
        raise ConfigError(
            f"ROUTER_MAX_ESCALATIONS must be between 0 and {MAX_ESCALATION_CEILING}"
        )

    technical = _clean(source.get("ROUTER_ESCALATE_ON_TECHNICAL")).lower()
    if technical not in ("", "0", "1", "true", "false", "yes", "no"):
        raise ConfigError("ROUTER_ESCALATE_ON_TECHNICAL must be true or false")

    log_path = _clean(source.get("ROUTER_LOG_PATH")) or str(
        state_dir() / "routing-decisions.jsonl"
    )
    return RouterSettings(
        mode=mode,
        economy=_slot(source, "economy", "ECONOMY_PROVIDER", "ECONOMY_MODEL"),
        strong=_slot(source, "strong", "STRONG_PROVIDER", "STRONG_MODEL"),
        specialist=_slot(source, "specialist", "SPECIALIST_PROVIDER", "SPECIALIST_MODEL"),
        openai_compatible_base_url=_base_url(source.get("OPENAI_COMPATIBLE_BASE_URL", "")),
        api_key_configured=bool(_clean(source.get("OPENAI_COMPATIBLE_API_KEY"))),
        max_escalations=budget,
        escalate_on_technical=technical in ("1", "true", "yes"),
        log_path=log_path,
    )
