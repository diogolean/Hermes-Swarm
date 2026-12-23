"""Provider adapters.

DeepSeek is the only provider this repository has called. OpenRouter,
Together AI, and fal.ai are declared from their public docs so a later
adapter can be added without changing profiles or the router. Declared
providers are not called.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from hermes_swarm.inference.deepseek import DEEPSEEK_BASE_URL, estimate_cost
from hermes_swarm.inference.errors import InferenceError, ProviderNotVerified
from hermes_swarm.inference.openai_chat import OpenAIChatClient

_DECLARED = (
    "This provider is declared from its public documentation and has not been tested. "
    "Hermes Swarm will not call it."
)


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    role: str
    protocol: str
    base_url: str
    auth_env: str
    auth_scheme: str
    verified: bool
    capabilities: tuple[str, ...]
    note: str

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "role": self.role,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "auth_env": self.auth_env,
            "auth_scheme": self.auth_scheme,
            "verified": self.verified,
            "capabilities": list(self.capabilities),
            "note": self.note,
        }


SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        name="deepseek",
        role="inference",
        protocol="openai-chat",
        base_url=DEEPSEEK_BASE_URL,
        auth_env="DEEPSEEK_API_KEY",
        auth_scheme="Bearer",
        verified=True,
        capabilities=("chat", "stream", "tools", "usage"),
        note=(
            "Called against the live model list on 2026-12-05. "
            "Base URL https://api.deepseek.com. Models deepseek-flash and deepseek-v4-pro."
        ),
    ),
    ProviderSpec(
        name="openrouter",
        role="inference",
        protocol="openai-chat",
        base_url="https://openrouter.ai/api/v1",
        auth_env="OPENROUTER_API_KEY",
        auth_scheme="Bearer",
        verified=False,
        capabilities=("chat",),
        note="Optional secondary provider. " + _DECLARED,
    ),
    ProviderSpec(
        name="together",
        role="inference",
        protocol="openai-chat",
        base_url="https://api.together.ai/v1",
        auth_env="TOGETHER_API_KEY",
        auth_scheme="Bearer",
        verified=False,
        capabilities=("chat",),
        note="Optional alternative inference provider. " + _DECLARED,
    ),
    ProviderSpec(
        name="fal",
        role="media",
        protocol="fal-queue",
        base_url="https://queue.fal.run",
        auth_env="FAL_KEY",
        auth_scheme="Key",
        verified=False,
        capabilities=("image", "video", "audio"),
        note=(
            "Optional media provider. Authentication is 'Authorization: Key'. "
            "It is not an OpenAI chat endpoint. " + _DECLARED
        ),
    ),
)

_BY_NAME = {spec.name: spec for spec in SPECS}


def get_spec(name: str) -> ProviderSpec:
    spec = _BY_NAME.get((name or "").strip().lower())
    if spec is None:
        raise InferenceError(f"provider {name!r} has no Hermes Swarm adapter")
    return spec


def list_specs() -> tuple[ProviderSpec, ...]:
    return SPECS


def build_client(
    name: str,
    env: Mapping[str, str],
    *,
    transport: object | None = None,
    timeout: float = 60,
) -> OpenAIChatClient:
    spec = get_spec(name)
    if not spec.verified or spec.protocol != "openai-chat":
        raise ProviderNotVerified(f"{spec.name}: {spec.note}")
    key = (env.get(spec.auth_env) or "").strip()
    if not key:
        raise InferenceError(
            f"Missing secret {spec.auth_env} for {spec.name}. "
            "Set it in the process environment. The value is not shown."
        )
    return OpenAIChatClient(
        provider=spec.name,
        base_url=spec.base_url,
        api_key=key,
        transport=transport,
        timeout=timeout,
        auth_scheme=spec.auth_scheme,
        cost_for=estimate_cost if spec.name == "deepseek" else None,
    )
