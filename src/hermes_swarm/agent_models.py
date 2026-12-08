"""Per-agent principal and QA model defaults. Keys never appear here."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes_swarm.bot_agents import FLASH_MODEL
from hermes_swarm.model_catalog import label_for, provider_for, read_provider_key, valid_model_id

DEFAULT_PRINCIPAL = FLASH_MODEL
DEFAULT_QA = FLASH_MODEL
_MAX_ROUNDS = 2


class AgentModelError(ValueError):
    """Principal and QA cannot be saved as requested."""


def models_path(home: Path) -> Path:
    return home / "swarm-bot" / "agent-models.json"


def default_models() -> dict[str, Any]:
    return {
        "principal": DEFAULT_PRINCIPAL,
        "qa": DEFAULT_QA,
        "qa_enabled": False,
        "qa_rounds": 1,
    }


def load_agent_models(home: Path, agent_id: str) -> dict[str, Any]:
    row = default_models()
    path = models_path(home)
    if not path.is_file():
        return row
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return row
    saved = loaded.get(agent_id) if isinstance(loaded, dict) else None
    if not isinstance(saved, dict):
        return row
    principal = str(saved.get("principal") or row["principal"])
    qa = str(saved.get("qa") or row["qa"])
    if valid_model_id(principal):
        row["principal"] = principal
    if valid_model_id(qa):
        row["qa"] = qa
    row["qa_enabled"] = bool(saved.get("qa_enabled"))
    try:
        rounds = int(saved.get("qa_rounds") or 1)
    except (TypeError, ValueError):
        rounds = 1
    row["qa_rounds"] = 1 if rounds < 1 else min(rounds, _MAX_ROUNDS)
    return row


def save_agent_models(
    home: Path,
    agent_id: str,
    *,
    principal: str,
    qa: str,
    qa_enabled: bool = False,
    qa_rounds: int = 1,
    available: list[str] | None = None,
) -> dict[str, Any]:
    if not valid_model_id(principal) or not valid_model_id(qa):
        raise AgentModelError("unknown model")
    if principal == qa:
        raise AgentModelError("principal and QA cannot be the same model")
    if available is not None and (principal not in available or qa not in available):
        raise AgentModelError("model is not available for a connected provider")
    try:
        rounds = int(qa_rounds)
    except (TypeError, ValueError) as exc:
        raise AgentModelError("QA rounds must be 1 or 2") from exc
    if rounds not in {1, 2}:
        raise AgentModelError("QA rounds must be 1 or 2")
    path = models_path(home)
    payload: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, json.JSONDecodeError):
            payload = {}
    row = {
        "principal": principal,
        "qa": qa,
        "qa_enabled": bool(qa_enabled),
        "qa_rounds": rounds,
    }
    payload[agent_id] = row
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return dict(row)


def connected_chat_models(home: Path) -> list[dict[str, str]]:
    """Known chat models whose provider has a key. OpenAI appears only after its key exists."""
    from hermes_swarm.model_catalog import LABELS, PROVIDERS

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for provider, spec in PROVIDERS.items():
        if spec["kind"] != "chat":
            continue
        if not read_provider_key(home, provider):
            continue
        for model_id, label in LABELS.items():
            if provider_for(model_id) != provider or model_id in seen:
                continue
            seen.add(model_id)
            rows.append({"id": model_id, "label": label, "provider": provider})
    return rows


def public_agent_models(home: Path, agent_id: str) -> dict[str, Any]:
    saved = load_agent_models(home, agent_id)
    available = connected_chat_models(home)
    ids = [item["id"] for item in available]
    return {
        **saved,
        "principal_label": label_for(str(saved["principal"])),
        "qa_label": label_for(str(saved["qa"])),
        "available": available,
        "principal_ready": saved["principal"] in ids,
        "qa_ready": saved["qa"] in ids,
    }
