"""Context meter, compaction, and today's usage. No secrets are stored here."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hermes_swarm.hermes_transcript import (
    append_assistant_note,
    db_for_profile,
    delete_panel_message,
    read_transcript_page,
    resolve_chat_target,
)
from hermes_swarm.supermemory_client import supermemory_add, supermemory_status

SAO_PAULO = ZoneInfo("America/Sao_Paulo")
KEEP_RECENT = 4
CONTEXT_WINDOW = 128_000
PRICES = {
    "deepseek-flash": (0.15, 0.60),
    "deepseek-v4-flash": (0.15, 0.60),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-v4-pro": (0.27, 1.10),
}


def _settings_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "context-settings.json"


def _ledger_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "usage-ledger.jsonl"


def _own(path: Path) -> None:
    path.chmod(0o640)
    try:
        os.chown(path, 10000, 10000)
    except OSError:
        pass


def load_settings(home: Path) -> dict:
    path = _settings_path(home)
    data = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            data = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            data = {}
    agents = data.get("agents") if isinstance(data.get("agents"), dict) else {}
    return {"agents": agents}


def agent_settings(home: Path, agent: str) -> dict:
    row = load_settings(home)["agents"].get(agent) if agent != "captain-first-mate" else {}
    row = row if isinstance(row, dict) else {}
    return {
        "ponytail": bool(row.get("ponytail")),
        "graphify": bool(row.get("graphify")),
        "supermemory_autosave": bool(row.get("supermemory_autosave")),
        "last_compacted_at": str(row.get("last_compacted_at") or ""),
    }


def save_agent_settings(home: Path, agent: str, patch: dict) -> dict:
    if not agent or agent == "captain-first-mate":
        raise ValueError("agent is not available")
    data = load_settings(home)
    row = agent_settings(home, agent)
    for key in ("ponytail", "graphify", "supermemory_autosave"):
        if key in patch:
            row[key] = bool(patch.get(key))
    if patch.get("last_compacted_at"):
        row["last_compacted_at"] = str(patch.get("last_compacted_at"))
    data["agents"][agent] = row
    path = _settings_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _own(path)
    return row


def estimate_tokens(text: str) -> int:
    return max(0, (len(text or "") + 3) // 4)


def _messages(home: Path, agent) -> list[dict]:
    profile, session = resolve_chat_target(home, agent)
    db = db_for_profile(home, profile)
    page = read_transcript_page(db, session, limit=120)
    rows = page.get("messages") if isinstance(page.get("messages"), list) else []
    return [row for row in rows if isinstance(row, dict)]


def context_status(home: Path, agent) -> dict:
    rows = _messages(home, agent) if home is not None else []
    tokens = sum(estimate_tokens(str(row.get("text") or "")) for row in rows)
    settings = agent_settings(home, agent.id)
    memory = supermemory_status(home, agent.id)
    return {
        "agent": agent.id,
        "messages": len(rows),
        "tokens": tokens,
        "window": CONTEXT_WINDOW,
        "percent": round((tokens / CONTEXT_WINDOW) * 100, 2) if CONTEXT_WINDOW else 0,
        "last_compacted_at": settings["last_compacted_at"],
        "ponytail": {"enabled": settings["ponytail"], "available": bool(shutil.which("ponytail"))},
        "graphify": {"enabled": settings["graphify"], "available": bool(shutil.which("graphify"))},
        "supermemory": {
            "connected": memory["connected"],
            "status": memory["status"],
            "autosave": settings["supermemory_autosave"],
        },
    }


def _summary(rows: list[dict], *, ponytail: bool) -> str:
    lines = ["Compacted context"]
    for row in rows:
        text = " ".join(str(row.get("text") or "").split())
        if ponytail and len(text) > 180:
            text = text[:180].rstrip() + "…"
        elif len(text) > 280:
            text = text[:280].rstrip() + "…"
        if text:
            lines.append(f"- {row.get('role')}: {text}")
    return "\n".join(lines)


def compact_agent(home: Path, agent, *, keep: int = KEEP_RECENT) -> dict:
    if agent.id == "captain-first-mate":
        raise ValueError("agent is not available")
    rows = _messages(home, agent)
    before = sum(estimate_tokens(str(row.get("text") or "")) for row in rows)
    if len(rows) <= keep:
        return {
            "ok": True,
            "compacted": False,
            "before_tokens": before,
            "after_tokens": before,
            "saved_tokens": 0,
            "kept": len(rows),
        }
    older, recent = rows[:-keep], rows[-keep:]
    settings = agent_settings(home, agent.id)
    summary = _summary(older, ponytail=settings["ponytail"])
    for row in older:
        delete_panel_message(home, agent, str(row.get("id") or ""))
    profile, session = resolve_chat_target(home, agent)
    append_assistant_note(db_for_profile(home, profile), session, summary, key=f"compact-{agent.id}")
    after_rows = _messages(home, agent)
    after = sum(estimate_tokens(str(row.get("text") or "")) for row in after_rows)
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    save_agent_settings(home, agent.id, {"last_compacted_at": stamp})
    saved_memory = False
    if settings["supermemory_autosave"] and supermemory_status(home, agent.id)["connected"]:
        saved_memory = bool(supermemory_add(home, agent.id, summary, {"agent": agent.id, "kind": "compact"}).get("ok"))
    return {
        "ok": True,
        "compacted": True,
        "before_tokens": before,
        "after_tokens": after,
        "saved_tokens": max(0, before - after),
        "kept": len(recent),
        "summary": summary,
        "supermemory_saved": saved_memory,
        "last_compacted_at": stamp,
    }


def price_for(model: str) -> tuple[float, float]:
    key = (model or "").strip().lower()
    if key in PRICES:
        return PRICES[key]
    if "flash" in key:
        return PRICES["deepseek-flash"]
    if "deepseek" in key:
        return PRICES["deepseek-chat"]
    return (0.15, 0.60)


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    pin, pout = price_for(model)
    return (max(0, prompt_tokens) * pin + max(0, completion_tokens) * pout) / 1_000_000


def append_usage(home: Path | None, *, agent: str, model: str, prompt_tokens: int, completion_tokens: int) -> None:
    if home is None or agent == "captain-first-mate":
        return
    path = _ledger_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "agent": agent,
        "model": model,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    _own(path)


def _today_bounds() -> tuple[datetime, datetime]:
    now = datetime.now(SAO_PAULO)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _parse_ts(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(SAO_PAULO)


def _ledger_rows(home: Path) -> list[dict]:
    path = _ledger_path(home)
    if not path.is_file():
        return []
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _sum_usage(rows: list[dict]) -> dict:
    prompt = completion = 0
    usd = 0.0
    by_agent: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    for row in rows:
        pin = int(row.get("prompt_tokens") or 0)
        pout = int(row.get("completion_tokens") or 0)
        model = str(row.get("model") or row.get("served_model") or "")
        agent = str(row.get("agent") or "")
        piece = cost_usd(model, pin, pout)
        prompt += pin
        completion += pout
        usd += piece
        for bucket, key in ((by_agent, agent or "-"), (by_model, model or "-")):
            item = bucket.setdefault(key, {"usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "tokens": 0})
            item["prompt_tokens"] += pin
            item["completion_tokens"] += pout
            item["tokens"] += pin + pout
            item["usd"] = round(item["usd"] + piece, 6)
    return {
        "usd": round(usd, 6),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "tokens": prompt + completion,
        "by_agent": by_agent,
        "by_model": by_model,
        "recorded": bool(rows),
    }


def _rows_since(home: Path, start: datetime) -> list[dict]:
    rows = []
    for row in _ledger_rows(home):
        stamp = _parse_ts(str(row.get("ts") or ""))
        if stamp is not None and stamp >= start:
            rows.append(row)
    if rows:
        return rows
    path = Path(home) / "swarm-bot" / "usage.db"
    if not path.is_file():
        return []
    try:
        from hermes_swarm.usage_store import telemetry
    except ImportError:
        return []
    try:
        found = telemetry(home, limit=2000)
    except Exception:
        return []
    kept = []
    for row in found if isinstance(found, list) else []:
        if not isinstance(row, dict):
            continue
        stamp = _parse_ts(str(row.get("ts") or ""))
        if stamp is None or stamp < start:
            continue
        kept.append(
            {
                "agent": row.get("agent") or "",
                "model": row.get("served_model") or row.get("requested_model") or "",
                "prompt_tokens": int(row.get("prompt_tokens") or 0),
                "completion_tokens": int(row.get("completion_tokens") or 0),
            }
        )
    return kept


def usage_period(home: Path | None, days: int) -> dict:
    if home is None:
        return {"available": False, "usd": None, "tokens": None, "days": days}
    now = datetime.now(SAO_PAULO)
    if days <= 1:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = _rows_since(home, start)
    if not rows:
        return {"available": False, "usd": None, "tokens": None, "days": days}
    summed = _sum_usage(rows)
    return {"available": True, "usd": summed["usd"], "tokens": summed["tokens"], "days": days}


def usage_periods(home: Path | None) -> dict:
    return {
        "today": usage_period(home, 1),
        "days_7": usage_period(home, 7),
        "days_30": usage_period(home, 30),
    }


def usage_today(home: Path | None) -> dict:
    empty = {
        "usd": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "tokens": 0,
        "by_agent": {},
        "by_model": {},
        "day": datetime.now(SAO_PAULO).date().isoformat(),
    }
    if home is None:
        return empty
    start, _now = _today_bounds()
    rows = []
    for row in _ledger_rows(home):
        stamp = _parse_ts(str(row.get("ts") or ""))
        if stamp is not None and stamp >= start:
            rows.append(row)
    if not rows:
        rows = _usage_db_today(home, start)
    prompt = completion = 0
    usd = 0.0
    by_agent: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    for row in rows:
        pin = int(row.get("prompt_tokens") or 0)
        pout = int(row.get("completion_tokens") or 0)
        model = str(row.get("model") or row.get("served_model") or "")
        agent = str(row.get("agent") or "")
        piece = cost_usd(model, pin, pout)
        prompt += pin
        completion += pout
        usd += piece
        for bucket, key in ((by_agent, agent or "-"), (by_model, model or "-")):
            item = bucket.setdefault(key, {"usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "tokens": 0})
            item["prompt_tokens"] += pin
            item["completion_tokens"] += pout
            item["tokens"] += pin + pout
            item["usd"] = round(item["usd"] + piece, 6)
    return {
        "usd": round(usd, 6),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "tokens": prompt + completion,
        "by_agent": by_agent,
        "by_model": by_model,
        "day": start.date().isoformat(),
    }


def _usage_db_today(home: Path, start: datetime) -> list[dict]:
    path = Path(home) / "swarm-bot" / "usage.db"
    if not path.is_file():
        return []
    try:
        from hermes_swarm.usage_store import telemetry
    except ImportError:
        return []
    try:
        rows = telemetry(home, limit=500)
    except Exception:
        return []
    found = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        stamp = _parse_ts(str(row.get("ts") or ""))
        if stamp is None or stamp < start:
            continue
        found.append(
            {
                "agent": row.get("agent") or "",
                "model": row.get("served_model") or row.get("requested_model") or "",
                "prompt_tokens": int(row.get("prompt_tokens") or 0),
                "completion_tokens": int(row.get("completion_tokens") or 0),
            }
        )
    return found
