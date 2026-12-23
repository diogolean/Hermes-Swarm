"""Provider reachability. Verified providers may be called. Others are not."""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from typing import Mapping

from hermes_swarm.inference.deepseek import DEEPSEEK_BASE_URL, ECONOMY_MODEL, STRONG_MODEL
from hermes_swarm.inference.registry import list_specs
from hermes_swarm.redact import redact
from hermes_swarm.secrets import configured_secret_values


def check_providers(env: Mapping[str, str], *, timeout: float = 20) -> list[dict[str, object]]:
    reports: list[dict[str, object]] = []
    for spec in list_specs():
        if spec.name == "deepseek" and spec.verified:
            reports.append(_deepseek(env, timeout=timeout))
            continue
        reports.append(
            {
                "provider": spec.name,
                "ok": False,
                "called": False,
                "kind": "not-verified" if not spec.verified else "no-health-check",
            }
        )
    return reports


def _deepseek(env: Mapping[str, str], *, timeout: float) -> dict[str, object]:
    key = (env.get("DEEPSEEK_API_KEY") or "").strip()
    if not key:
        return {"provider": "deepseek", "ok": False, "called": False, "kind": "unconfigured"}
    request = urllib.request.Request(
        DEEPSEEK_BASE_URL + "/models",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
        method="GET",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(200_000)
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read(20_000)
        status = exc.code
    except Exception as exc:
        return {
            "provider": "deepseek",
            "ok": False,
            "called": True,
            "kind": "unavailable",
            "detail": redact(str(exc), extra=configured_secret_values(env)),
        }
    latency_ms = int((time.monotonic() - started) * 1000)
    text = body.decode("utf-8", errors="replace")
    return {
        "provider": "deepseek",
        "ok": status == 200 and ECONOMY_MODEL in text and STRONG_MODEL in text,
        "called": True,
        "kind": "models",
        "status": status,
        "latency_ms": latency_ms,
        "economy_model": ECONOMY_MODEL,
        "strong_model": STRONG_MODEL,
    }
