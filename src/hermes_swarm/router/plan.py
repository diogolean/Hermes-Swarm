"""Build a Hermes CLI invocation from a selected decision.

The plan names environment variables. It does not copy secret values.
"""

from __future__ import annotations

from hermes_swarm.router.decide import Decision


class PlanError(ValueError):
    """The decision cannot be turned into a Hermes invocation."""


def invocation_plan(decision: Decision, prompt: str, *, profile: str) -> dict[str, object]:
    if decision.status != "selected":
        raise PlanError(f"decision status is {decision.status}: {decision.reason}")
    if not profile.strip():
        raise PlanError("a Hermes profile name is required")
    if not prompt.strip():
        raise PlanError("prompt is empty")
    argv = [
        "hermes",
        "-p",
        profile.strip(),
        "--provider",
        decision.provider,
        "-m",
        decision.model,
        "-z",
        prompt,
    ]
    env_refs: dict[str, str] = {"HERMES_INFERENCE_MODEL": decision.model}
    notes = [
        "hermes-swarm run executes this provider and model through the Swarm adapter.",
        "This plan does not launch Hermes and does not copy an API key.",
        "Use the argv when the turn should go through a Hermes profile, session, and tools.",
    ]
    if decision.provider == "custom":
        env_refs["OPENAI_BASE_URL"] = decision.base_url
        env_refs["OPENAI_API_KEY"] = "OPENAI_COMPATIBLE_API_KEY"
        notes.append(
            "custom uses the Hermes OpenAI-compatible provider. "
            "OPENAI_API_KEY is read from OPENAI_COMPATIBLE_API_KEY in the process environment."
        )
    return {
        "argv": argv,
        "env_refs": env_refs,
        "profile": profile.strip(),
        "provider": decision.provider,
        "model": decision.model,
        "notes": notes,
    }
