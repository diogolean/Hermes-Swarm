"""Verified DeepSeek rates and model ids.

Observed with GET https://api.deepseek.com/models on 2026-12-05.
Prices are the published USD rates per 1M tokens from
https://api-docs.deepseek.com/quick_start/pricing/ on that date.
Peak hours there are 01:00-04:00 and 06:00-10:00 UTC, Monday through Friday.
This estimate does not subtract Chinese public holidays, so a holiday inside
a peak window is priced as peak.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
ECONOMY_MODEL = "deepseek-flash"
SPECIALIST_MODEL = "deepseek-flash"
STRONG_MODEL = "deepseek-v4-pro"

# Legacy ids still accepted by DeepSeek and billed as Flash. They are not
# the default, and they were not in the live model list.
_FLASH_IDS = frozenset(
    {
        ECONOMY_MODEL,
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
    }
)

# (cache hit input, cache miss input, output) USD per 1M tokens.
_OFF_PEAK = {
    "flash": (Decimal("0.003"), Decimal("0.15"), Decimal("0.6")),
    "pro": (Decimal("0.022"), Decimal("0.66"), Decimal("1.98")),
}
_PEAK = {
    "flash": (Decimal("0.006"), Decimal("0.3"), Decimal("1.2")),
    "pro": (Decimal("0.044"), Decimal("1.32"), Decimal("3.96")),
}


def family(model: str) -> str | None:
    if model in _FLASH_IDS:
        return "flash"
    if model == STRONG_MODEL:
        return "pro"
    return None


def is_peak(moment: datetime) -> bool:
    """Return whether DeepSeek's published peak window contains ``moment``."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    utc = moment.astimezone(timezone.utc)
    if utc.weekday() >= 5:
        return False
    hour = utc.hour
    return (1 <= hour < 4) or (6 <= hour < 10)


def estimate_cost(model: str, usage: object, moment: datetime | None = None) -> tuple[str | None, str]:
    """Return ``(usd string, basis)``. Unknown models get a null cost."""
    kind = family(model)
    if kind is None:
        return None, "no DeepSeek rate published for this model id"
    when = moment or datetime.now(timezone.utc)
    peak = is_peak(when)
    hit_rate, miss_rate, output_rate = (_PEAK if peak else _OFF_PEAK)[kind]
    hit = _tokens(usage, "cache_hit_tokens")
    miss = _tokens(usage, "cache_miss_tokens")
    output = _tokens(usage, "completion_tokens")
    total = (
        Decimal(hit) * hit_rate + Decimal(miss) * miss_rate + Decimal(output) * output_rate
    ) / Decimal(1_000_000)
    quantized = total.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    window = "peak" if peak else "off-peak"
    basis = (
        f"DeepSeek published {kind} {window} rates per 1M tokens as of 2026-12-05. "
        "Chinese public holidays are not subtracted."
    )
    return format(quantized, "f"), basis


def _tokens(usage: object, name: str) -> int:
    value = getattr(usage, name, 0)
    return value if isinstance(value, int) and value >= 0 else 0
