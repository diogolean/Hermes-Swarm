"""One-step escalation to the strong slot.

The strong slot is not retried. A technical failure stays on the Hermes
fallback chain unless the operator sets ``ROUTER_ESCALATE_ON_TECHNICAL``.
"""

from __future__ import annotations

from master_hermes.router.config import RouterSettings
from master_hermes.router.decide import Decision, decide
from master_hermes.router.validate import Validation

_QUALITY_KINDS = frozenset({"tool_call", "structured", "incomplete"})


def escalate(
    task: str,
    settings: RouterSettings,
    decision: Decision,
    validation: Validation,
    *,
    profile: str = "",
    economy_bias: str = "",
) -> Decision | None:
    """Return the next decision, or ``None`` when the chain must stop."""
    if validation.ok or decision.status != "selected":
        return None
    if validation.kind == "technical" and not settings.escalate_on_technical:
        return None
    if validation.kind not in _QUALITY_KINDS and validation.kind != "technical":
        return None
    if decision.escalation >= settings.max_escalations:
        return None
    if decision.slot == "strong":
        return None
    return decide(
        task,
        settings,
        profile=profile or decision.profile,
        economy_bias=economy_bias,
        escalation=decision.escalation + 1,
        escalated_from=decision.slot,
        force_slot="strong",
    )
