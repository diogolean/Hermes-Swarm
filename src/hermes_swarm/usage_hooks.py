"""Record panel inference calls into usage_store."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from hermes_swarm.model_guarantee import models_equivalent
from hermes_swarm.pricing import cost_usd
from hermes_swarm.usage_store import record_event


def log_inference(
    home: Path | None,
    *,
    agent: str,
    kind: str,
    requested_provider: str,
    served_provider: str,
    requested_model: str,
    served_model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    images: int = 0,
    video_seconds: float = 0.0,
    duration_ms: float = 0,
    status: str = "ok",
    error: str = "",
    run_id: str = "",
    cost_override: str | None = None,
    cost_estimated: bool | None = None,
    retries: int = 0,
    http_503: int = 0,
    skills_snapshot: str = "",
) -> None:
    if home is None:
        return
    usd = cost_override
    estimated = cost_estimated
    basis = ""
    if usd is None:
        usd, est, basis = cost_usd(
            model=served_model or requested_model,
            provider=served_provider or requested_provider,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            images=images,
            video_seconds=video_seconds,
            home=home,
        )
        if estimated is None:
            estimated = est
    record_event(
        home,
        {
            "agent": agent,
            "kind": kind,
            "requested_provider": requested_provider,
            "served_provider": served_provider,
            "requested_model": requested_model,
            "served_model": served_model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "images": images,
            "video_seconds": video_seconds,
            "cost_usd": usd,
            "cost_estimated": estimated,
            "duration_ms": duration_ms,
            "status": status,
            "error": error,
            "run_id": run_id,
            "model_mismatch": not models_equivalent(requested_model, served_model),
            "retries": retries,
            "http_503": http_503,
            "skills_snapshot": skills_snapshot,
        },
    )
    try:
        from hermes_swarm.context_compact import append_usage

        append_usage(
            home,
            agent=agent,
            model=served_model or requested_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    except Exception:
        pass


class UsageTimer:
    def __init__(self) -> None:
        self._start = time.perf_counter()

    def ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000.0