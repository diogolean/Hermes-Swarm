"""Choose a Hermes provider and model for one task.

AUTO classifies the task and records why. MANUAL requires an explicit slot
or an explicit provider and model. Neither mode invents a model id.
"""

from __future__ import annotations

from dataclasses import dataclass

from master_hermes.router.classify import classify_task
from master_hermes.router.config import ConfigError, RouterSettings


@dataclass(frozen=True)
class Decision:
    mode: str
    task_class: str
    slot: str
    provider: str
    model: str
    base_url: str
    reason: str
    status: str
    escalation: int
    escalated_from: str
    profile: str

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "task_class": self.task_class,
            "slot": self.slot,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "reason": self.reason,
            "status": self.status,
            "escalation": self.escalation,
            "escalated_from": self.escalated_from,
            "profile": self.profile,
        }


def _custom_base_url(settings: RouterSettings, provider: str) -> tuple[str, str]:
    """Return ``(base_url, error)``. Error is empty when the slot can be used."""
    if provider != "custom":
        return "", ""
    if not settings.openai_compatible_base_url:
        return "", "custom provider requires OPENAI_COMPATIBLE_BASE_URL"
    return settings.openai_compatible_base_url, ""


def decide(
    task: str,
    settings: RouterSettings,
    *,
    profile: str = "",
    economy_bias: str = "",
    slot: str = "",
    provider: str = "",
    model: str = "",
    escalation: int = 0,
    escalated_from: str = "",
    force_slot: str = "",
) -> Decision:
    """Return a routing decision.

    ``force_slot`` is used only by the escalation step so a retry does not
    get classified again and sent back to the same slot.
    """
    if escalation < 0:
        raise ConfigError("escalation count cannot be negative")

    task_class = classify_task(task)
    explicit_provider = provider.strip()
    explicit_model = model.strip()
    explicit_slot = (force_slot or slot).strip().lower()

    if settings.mode.value == "manual" and not force_slot:
        return _manual(
            settings,
            task_class=task_class,
            profile=profile,
            slot=explicit_slot,
            provider=explicit_provider,
            model=explicit_model,
            escalation=escalation,
            escalated_from=escalated_from,
        )

    chosen = explicit_slot or task_class
    if (
        not explicit_slot
        and task_class == "economy"
        and economy_bias in ("economy", "strong", "specialist")
    ):
        chosen = economy_bias
        reason = f"auto class {task_class}; profile bias {economy_bias}"
    elif explicit_slot:
        reason = f"forced slot {explicit_slot} after {escalated_from or 'validation'}"
    else:
        reason = f"auto class {task_class}"

    try:
        selected = settings.slot(chosen)
    except ConfigError as exc:
        return _rejected(
            settings, task_class, chosen, profile, str(exc), escalation, escalated_from
        )

    if not selected.configured:
        return Decision(
            mode=settings.mode.value,
            task_class=task_class,
            slot=chosen,
            provider="",
            model="",
            base_url="",
            reason=f"{reason}; {chosen} slot is not configured",
            status="unconfigured",
            escalation=escalation,
            escalated_from=escalated_from,
            profile=profile,
        )

    base_url, error = _custom_base_url(settings, selected.provider)
    if error:
        return _rejected(
            settings, task_class, chosen, profile, error, escalation, escalated_from
        )
    return Decision(
        mode=settings.mode.value,
        task_class=task_class,
        slot=chosen,
        provider=selected.provider,
        model=selected.model,
        base_url=base_url,
        reason=reason,
        status="selected",
        escalation=escalation,
        escalated_from=escalated_from,
        profile=profile,
    )


def _manual(
    settings: RouterSettings,
    *,
    task_class: str,
    profile: str,
    slot: str,
    provider: str,
    model: str,
    escalation: int,
    escalated_from: str,
) -> Decision:
    if provider or model:
        if not provider or not model:
            return _rejected(
                settings,
                task_class,
                slot or "manual",
                profile,
                "manual override requires both provider and model",
                escalation,
                escalated_from,
            )
        if "\n" in provider or "\n" in model or "${" in model:
            return _rejected(
                settings,
                task_class,
                "manual",
                profile,
                "manual override contains a forbidden character",
                escalation,
                escalated_from,
            )
        try:
            from master_hermes.providers import ProviderCatalogError, load_catalog

            canonical = load_catalog().resolve(provider).name
        except ProviderCatalogError as exc:
            return _rejected(
                settings, task_class, "manual", profile, str(exc), escalation, escalated_from
            )
        base_url, error = _custom_base_url(settings, canonical)
        if error:
            return _rejected(
                settings, task_class, "manual", profile, error, escalation, escalated_from
            )
        return Decision(
            mode="manual",
            task_class=task_class,
            slot="manual",
            provider=canonical,
            model=model,
            base_url=base_url,
            reason="manual provider and model override",
            status="selected",
            escalation=escalation,
            escalated_from=escalated_from,
            profile=profile,
        )

    if not slot:
        return _rejected(
            settings,
            task_class,
            "manual",
            profile,
            "manual mode requires --slot or both --provider and --model",
            escalation,
            escalated_from,
        )
    try:
        selected = settings.slot(slot)
    except ConfigError as exc:
        return _rejected(
            settings, task_class, slot, profile, str(exc), escalation, escalated_from
        )
    if not selected.configured:
        return Decision(
            mode="manual",
            task_class=task_class,
            slot=slot,
            provider="",
            model="",
            base_url="",
            reason=f"manual slot {slot} is not configured",
            status="unconfigured",
            escalation=escalation,
            escalated_from=escalated_from,
            profile=profile,
        )
    base_url, error = _custom_base_url(settings, selected.provider)
    if error:
        return _rejected(
            settings, task_class, slot, profile, error, escalation, escalated_from
        )
    return Decision(
        mode="manual",
        task_class=task_class,
        slot=slot,
        provider=selected.provider,
        model=selected.model,
        base_url=base_url,
        reason=f"manual slot {slot}",
        status="selected",
        escalation=escalation,
        escalated_from=escalated_from,
        profile=profile,
    )


def _rejected(
    settings: RouterSettings,
    task_class: str,
    slot: str,
    profile: str,
    reason: str,
    escalation: int,
    escalated_from: str,
) -> Decision:
    return Decision(
        mode=settings.mode.value,
        task_class=task_class,
        slot=slot,
        provider="",
        model="",
        base_url="",
        reason=reason,
        status="rejected",
        escalation=escalation,
        escalated_from=escalated_from,
        profile=profile,
    )
