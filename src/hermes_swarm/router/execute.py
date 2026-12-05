"""Run the selected model.

One primary call, at most one quality escalation to the strong slot, and at
most one technical fallback to a different provider. The strong slot is not
escalated again. A 429 is not retried on the same provider. Credentials are
not written to the result or the log.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_swarm.inference.errors import (
    AuthenticationError,
    InferenceError,
    ProviderNotVerified,
    ProviderTimeout,
    ProviderUnavailable,
    RateLimitError,
)
from hermes_swarm.inference.registry import build_client
from hermes_swarm.inference.usage import Completion
from hermes_swarm.redact import redact
from hermes_swarm.router.config import RouterSettings
from hermes_swarm.secrets import configured_secret_values
from hermes_swarm.router.decide import Decision, decide
from hermes_swarm.router.escalate import escalate
from hermes_swarm.router.validate import Validation, validate_response


@dataclass(frozen=True)
class Attempt:
    provider: str
    model: str
    slot: str
    ok: bool
    kind: str
    latency_ms: int
    usage: dict[str, int]
    estimated_cost_usd: str | None
    cost_basis: str
    content: str
    error: str

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "slot": self.slot,
            "ok": self.ok,
            "kind": self.kind,
            "latency_ms": self.latency_ms,
            "usage": self.usage,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cost_basis": self.cost_basis,
            "content": self.content,
            "error": self.error,
        }


@dataclass
class Execution:
    decision: Decision
    attempts: list[Attempt] = field(default_factory=list)
    validation: Validation | None = None
    escalated: bool = False
    fallback_used: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.attempts) and self.attempts[-1].ok

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "escalated": self.escalated,
            "fallback_used": self.fallback_used,
            "decision": self.decision.as_dict(),
            "validation": self.validation.as_dict() if self.validation else None,
            "attempts": [item.as_dict() for item in self.attempts],
        }


def execute_task(
    task: str,
    settings: RouterSettings,
    *,
    profile: str = "",
    economy_bias: str = "",
    slot: str = "",
    provider: str = "",
    model: str = "",
    clients: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    tools: list[dict[str, Any]] | None = None,
    stream: bool = False,
    max_tokens: int | None = None,
    expect_json: bool = False,
    record: bool = True,
) -> Execution:
    decision = decide(
        task,
        settings,
        profile=profile,
        economy_bias=economy_bias,
        slot=slot,
        provider=provider,
        model=model,
    )
    execution = Execution(decision=decision)
    if decision.status != "selected":
        execution.attempts.append(
            Attempt(
                provider=decision.provider,
                model=decision.model,
                slot=decision.slot,
                ok=False,
                kind=decision.status,
                latency_ms=0,
                usage={},
                estimated_cost_usd=None,
                cost_basis="",
                content="",
                error=decision.reason,
            )
        )
        _record(settings, execution, task, record)
        return execution

    process = os.environ if env is None else env
    calls_left = 1 + settings.max_escalations + (1 if settings.fallback_provider else 0)
    current = decision
    used_fallback = False
    while calls_left > 0:
        calls_left -= 1
        completion, failure = _call(
            current,
            settings,
            task,
            clients=clients,
            env=process,
            tools=tools,
            stream=stream,
            max_tokens=max_tokens,
        )
        if failure is not None:
            attempt = _failed_attempt(current, failure)
            execution.attempts.append(attempt)
            if (
                not used_fallback
                and settings.fallback_provider
                and settings.fallback_provider != current.provider
                and _is_technical(failure)
                and calls_left > 0
            ):
                used_fallback = True
                execution.fallback_used = True
                current = _fallback_decision(current, settings)
                continue
            break
        assert completion is not None
        validation = validate_response(completion.response_payload(), expect_json=expect_json)
        execution.validation = validation
        execution.attempts.append(_ok_attempt(current, completion, validation))
        if validation.ok:
            break
        nxt = escalate(
            task,
            settings,
            current,
            validation,
            profile=profile,
            economy_bias=economy_bias,
        )
        if nxt is None or calls_left <= 0:
            break
        execution.escalated = True
        current = nxt
    _record(settings, execution, task, record)
    return execution


def _call(
    decision: Decision,
    settings: RouterSettings,
    task: str,
    *,
    clients: dict[str, Any] | None,
    env: dict[str, str],
    tools: list[dict[str, Any]] | None,
    stream: bool,
    max_tokens: int | None,
) -> tuple[Completion | None, Exception | None]:
    try:
        client = _client(decision.provider, clients, env)
    except (InferenceError, ProviderNotVerified) as exc:
        return None, exc
    extra = None
    if decision.provider == "deepseek":
        extra = {"thinking": {"type": settings.deepseek_thinking}}
    try:
        completion = client.complete(
            model=decision.model,
            messages=[{"role": "user", "content": task}],
            tools=tools,
            stream=stream,
            max_tokens=max_tokens,
            extra_body=extra,
        )
    except (AuthenticationError, RateLimitError, ProviderTimeout, ProviderUnavailable, InferenceError) as exc:
        return None, exc
    return completion, None


def _client(provider: str, clients: dict[str, Any] | None, env: dict[str, str]) -> Any:
    if clients is not None and provider in clients:
        return clients[provider]
    return build_client(provider, env)


def _fallback_decision(current: Decision, settings: RouterSettings) -> Decision:
    return Decision(
        mode=current.mode,
        task_class=current.task_class,
        slot="fallback",
        provider=settings.fallback_provider,
        model=settings.fallback_model,
        base_url="",
        reason=f"technical fallback from {current.provider}",
        status="selected",
        escalation=current.escalation,
        escalated_from=current.slot,
        profile=current.profile,
    )


def _is_technical(exc: Exception) -> bool:
    return isinstance(exc, (RateLimitError, ProviderTimeout, ProviderUnavailable))


def _failed_attempt(decision: Decision, exc: Exception) -> Attempt:
    if isinstance(exc, AuthenticationError):
        kind = "authentication"
    elif isinstance(exc, RateLimitError):
        kind = "rate_limit"
    elif isinstance(exc, ProviderTimeout):
        kind = "timeout"
    elif isinstance(exc, ProviderNotVerified):
        kind = "not_verified"
    else:
        kind = "technical"
    return Attempt(
        provider=decision.provider,
        model=decision.model,
        slot=decision.slot,
        ok=False,
        kind=kind,
        latency_ms=0,
        usage={},
        estimated_cost_usd=None,
        cost_basis="",
        content="",
        error=_redact(str(exc)),
    )


def _ok_attempt(decision: Decision, completion: Completion, validation: Validation) -> Attempt:
    return Attempt(
        provider=decision.provider,
        model=completion.model or decision.model,
        slot=decision.slot,
        ok=validation.ok,
        kind=validation.kind,
        latency_ms=completion.latency_ms,
        usage=completion.usage.as_dict(),
        estimated_cost_usd=completion.estimated_cost_usd,
        cost_basis=completion.cost_basis,
        content=_redact(completion.content)[:2000],
        error="" if validation.ok else validation.detail,
    )


def _redact(text: str) -> str:
    return redact(text, extra=configured_secret_values())


def _record(settings: RouterSettings, execution: Execution, task: str, enabled: bool) -> None:
    if not enabled:
        return
    target = Path(settings.log_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "task": _redact(task)[:500],
        "execution": execution.as_dict(),
    }
    encoded = json.dumps(row, ensure_ascii=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(encoded + "\n")
