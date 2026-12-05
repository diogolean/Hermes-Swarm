"""Append routing decisions as JSON lines. Secrets in the task text are redacted."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from master_hermes.redact import redact
from master_hermes.router.decide import Decision
from master_hermes.router.validate import Validation


def record_decision(
    path: str | Path,
    decision: Decision,
    *,
    task: str,
    validation: Validation | None = None,
) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "task": redact(task)[:500],
        "decision": decision.as_dict(),
    }
    if validation is not None:
        row["validation"] = validation.as_dict()
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=True) + "\n")
    return target
