"""Token usage and a completion that never carries an API key."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
        }


@dataclass(frozen=True)
class Completion:
    provider: str
    model: str
    content: str
    finish_reason: str
    tool_calls: tuple[dict[str, Any], ...] = ()
    usage: Usage = field(default_factory=Usage)
    latency_ms: int = 0
    estimated_cost_usd: str | None = None
    cost_basis: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "content": self.content,
            "finish_reason": self.finish_reason,
            "tool_calls": list(self.tool_calls),
            "usage": self.usage.as_dict(),
            "latency_ms": self.latency_ms,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cost_basis": self.cost_basis,
        }

    def response_payload(self) -> dict[str, Any]:
        """OpenAI-shaped payload for the existing response validator."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = list(self.tool_calls)
        return {
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": self.finish_reason,
                }
            ],
            "usage": self.usage.as_dict(),
        }


def usage_from_payload(payload: dict[str, Any] | None) -> Usage:
    if not isinstance(payload, dict):
        return Usage()
    details = payload.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
        cached = details["cached_tokens"]
    hit = payload.get("prompt_cache_hit_tokens")
    miss = payload.get("prompt_cache_miss_tokens")
    prompt = _int(payload.get("prompt_tokens"))
    if isinstance(hit, int):
        cached = hit
    if not isinstance(miss, int):
        miss = max(prompt - cached, 0)
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=_int(payload.get("completion_tokens")),
        total_tokens=_int(payload.get("total_tokens")),
        cache_hit_tokens=cached,
        cache_miss_tokens=miss,
    )


def _int(value: object) -> int:
    return value if isinstance(value, int) and value >= 0 else 0
