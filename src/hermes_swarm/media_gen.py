"""fal.ai image generation for panel agents."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from urllib.request import Request

from hermes_swarm.model_catalog import read_provider_key
from hermes_swarm.pricing import quote_listing
from hermes_swarm.usage_hooks import log_inference
from hermes_swarm.usage_store import media_cap_ok

DEFAULT_IMAGE_MODEL = "fal-ai/fast-sdxl"


def estimate_usd(model: str) -> float:
    quote = quote_listing(model, "fal")
    if quote.get("unit") == "image":
        return float(quote.get("price_in") or 0.05)
    return 0.05


def generate_image(home: Path, prompt: str, *, model: str = DEFAULT_IMAGE_MODEL, opener, agent: str = "general") -> dict:
    key = read_provider_key(home, "fal")
    if not key:
        raise ValueError("fal.ai is not connected")
    est = estimate_usd(model)
    ok, reason = media_cap_ok(home, est)
    if not ok:
        raise ValueError(reason)
    url = f"https://fal.run/{model}"
    body = json.dumps({"prompt": prompt, "image_size": "square_hd"}).encode()
    request = Request(url, data=body, headers={"Authorization": f"Key {key}", "Content-Type": "application/json"}, method="POST")
    started = time.perf_counter()
    with opener(request, timeout=120) as response:
        raw = response.read()
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    payload = json.loads(raw.decode("utf-8"))
    images = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(images, list) or not images:
        raise ValueError("fal.ai returned no image")
    first = images[0]
    image_url = first.get("url") if isinstance(first, dict) else ""
    if not image_url:
        raise ValueError("fal.ai returned no image url")
    fetch = Request(str(image_url), method="GET")
    with opener(fetch, timeout=120) as response:
        data = response.read()
    folder = home / "attachments" / f"generated-{agent}"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex[:12]}.png"
    path = folder / name
    path.write_bytes(data)
    duration_ms = (time.perf_counter() - started) * 1000.0
    log_inference(
        home,
        agent=agent,
        kind="image",
        requested_provider="fal",
        served_provider="fal",
        requested_model=model,
        served_model=model,
        images=1,
        duration_ms=duration_ms,
        cost_override=str(est),
        cost_estimated=True,
        status="ok",
    )
    return {
        "path": str(path),
        "name": name,
        "model": model,
        "estimate_usd": est,
        "prompt": prompt[:200],
    }