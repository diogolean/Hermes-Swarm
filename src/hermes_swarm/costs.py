"""Unified HERDZ spend: agent usage.db plus Captain / captain-swarm runs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from hermes_swarm.usage_store import _connect, _db_path

LEDGER_NAME = "captain-spend.jsonl"
DEFAULT_WORKSPACE_ROOT = "/srv/hermes/captain-workspaces"
_DATE = "%Y-%m-%d"


def herdz_tz() -> ZoneInfo:
    name = (os.environ.get("HERDZ_TZ") or "America/Sao_Paulo").strip() or "America/Sao_Paulo"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("America/Sao_Paulo")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> datetime:
    return datetime.now(herdz_tz())


def _today() -> date:
    return _now().date()


def parse_day(value: str) -> date:
    text = (value or "").strip()
    try:
        return datetime.strptime(text, _DATE).date()
    except ValueError as exc:
        raise ValueError("dates must be YYYY-MM-DD") from exc


def _day_of(ts: str) -> date | None:
    text = (ts or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.strptime(text[:10], _DATE).date()
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(herdz_tz()).date()


def _as_float(value: Any) -> float:
    try:
        if value is None or str(value).strip() == "":
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value: Any) -> int:
    try:
        if value is None or str(value).strip() == "":
            return 0
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _tokens_from(payload: dict[str, Any]) -> dict[str, int]:
    nested = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    source = {**usage, **nested, **payload}
    return {
        "input": _as_int(source.get("input") or source.get("prompt_tokens") or source.get("input_tokens")),
        "output": _as_int(source.get("output") or source.get("completion_tokens") or source.get("output_tokens")),
        "cache_read": _as_int(source.get("cache_read") or source.get("cacheRead") or source.get("cache_read_tokens")),
        "cache_write": _as_int(source.get("cache_write") or source.get("cacheWrite") or source.get("cache_write_tokens")),
    }


def _cost_from(payload: dict[str, Any]) -> float:
    if payload.get("cost_usd") is not None:
        return _as_float(payload.get("cost_usd"))
    cost = payload.get("cost")
    if isinstance(cost, dict):
        if cost.get("total") is not None:
            return _as_float(cost.get("total"))
        return sum(_as_float(cost.get(key)) for key in ("input", "output", "cacheRead", "cacheWrite", "cache_read", "cache_write"))
    if cost is not None:
        return _as_float(cost)
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    nested = usage.get("cost")
    if isinstance(nested, dict) and nested.get("total") is not None:
        return _as_float(nested.get("total"))
    return _as_float(usage.get("cost_usd"))


def ledger_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / LEDGER_NAME


def _append_root(roots: list[Path], path: Path) -> None:
    resolved = path.expanduser()
    if resolved not in roots:
        roots.append(resolved)


def workspace_roots(home: Path | None = None) -> list[Path]:
    """Captain workspaces scanned for `.swarm/cost.json`.

    Live VPS default is `/srv/hermes/captain-workspaces`. Override with
    `HERDZ_CAPTAIN_WORKSPACE_ROOT`. Fall back to `/workspace` when that path
    exists. Also honor live Captain's `HERDZ_CAPTAIN_WORKSPACES`.
    """
    roots: list[Path] = []
    override = os.environ.get("HERDZ_CAPTAIN_WORKSPACE_ROOT", "").strip()
    if override:
        _append_root(roots, Path(override))
    else:
        _append_root(roots, Path(DEFAULT_WORKSPACE_ROOT))
        fallback = Path("/workspace")
        if fallback.exists():
            _append_root(roots, fallback)
    raw = os.environ.get("HERDZ_CAPTAIN_WORKSPACES", "").strip()
    if raw:
        for part in raw.split(os.pathsep):
            if part.strip():
                _append_root(roots, Path(part.strip()))
    if home is not None:
        _append_root(roots, Path(home) / "swarm-bot" / "captain-workspaces")
    return roots


def _iter_cost_files(home: Path) -> Iterable[Path]:
    seen: set[Path] = set()
    for root in workspace_roots(home):
        if not root.exists():
            continue
        candidates: list[Path] = []
        direct = root / ".swarm" / "cost.json"
        if direct.is_file():
            candidates.append(direct)
        if root.is_dir():
            try:
                children = list(root.iterdir())
            except OSError:
                children = []
            for child in children:
                path = child / ".swarm" / "cost.json"
                if path.is_file():
                    candidates.append(path)
        for path in candidates:
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def _records_from_cost_file(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    project = path.parent.parent.name
    rows: list[Any]
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("runs"), list):
            rows = payload["runs"]
        elif isinstance(payload.get("spend"), list):
            rows = payload["spend"]
        elif isinstance(payload.get("records"), list):
            rows = payload["records"]
        else:
            rows = [payload]
    else:
        return []
    out: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        row.setdefault("project", project)
        row.setdefault("workspace", str(path.parent.parent))
        row.setdefault("source_file", str(path))
        out.append(row)
    return out


def _run_id_for(record: dict[str, Any]) -> str:
    for key in ("run_id", "id", "session_id", "sessionId"):
        value = str(record.get(key) or "").strip()
        if value:
            return value
    blob = json.dumps(record, sort_keys=True, default=str).encode("utf-8")
    return "cap_" + hashlib.sha256(blob).hexdigest()[:16]


def _normalize_captain_record(record: dict[str, Any]) -> dict[str, Any]:
    tokens = _tokens_from(record)
    ts = str(
        record.get("ts")
        or record.get("ended_at")
        or record.get("started_at")
        or record.get("timestamp")
        or _utc_now().replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    model = str(record.get("model") or record.get("served_model") or record.get("model_id") or "")
    provider = str(record.get("provider") or record.get("served_provider") or "")
    if not provider and "/" in model:
        provider = model.split("/", 1)[0]
    project = str(record.get("project") or record.get("workspace_name") or record.get("agent") or "captain")
    return {
        "ts": ts,
        "source": "captain",
        "agent": str(record.get("agent") or "captain"),
        "project": project,
        "model": model,
        "provider": provider,
        "kind": str(record.get("kind") or "captain"),
        "input_tokens": tokens["input"],
        "output_tokens": tokens["output"],
        "cache_read_tokens": tokens["cache_read"],
        "cache_write_tokens": tokens["cache_write"],
        "cost_usd": round(_cost_from(record), 8),
        "run_id": _run_id_for(record),
        "status": str(record.get("status") or "ok"),
    }


def _read_ledger(home: Path) -> list[dict[str, Any]]:
    path = ledger_path(home)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    return rows


def _usage_run_ids(home: Path) -> set[str]:
    db = _db_path(home)
    if not db.is_file():
        return set()
    try:
        with _connect(home) as connection:
            rows = connection.execute("select run_id from usage_events where run_id != ''").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[0]) for row in rows if str(row[0] or "").strip()}


def ingest_captain_spend(home: Path) -> dict[str, int]:
    """Append unseen Captain cost.json runs to the durable JSONL ledger."""
    home = Path(home)
    path = ledger_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    known = {str(row.get("run_id") or "") for row in _read_ledger(home)}
    known.update(_usage_run_ids(home))
    added = 0
    scanned = 0
    fresh: list[dict[str, Any]] = []
    for cost_file in _iter_cost_files(home):
        for raw in _records_from_cost_file(cost_file):
            scanned += 1
            row = _normalize_captain_record(raw)
            if row["run_id"] in known:
                continue
            known.add(row["run_id"])
            fresh.append(row)
            added += 1
    if fresh:
        with path.open("a", encoding="utf-8") as handle:
            for row in fresh:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    ledger_ids = {str(row.get("run_id") or "") for row in _read_ledger(home)}
    return {"scanned": scanned, "added": added, "ledger": len(ledger_ids)}


def _agent_rows(home: Path) -> list[dict[str, Any]]:
    db = _db_path(home)
    if not db.is_file():
        return []
    try:
        with _connect(home) as connection:
            rows = connection.execute("select * from usage_events order by id asc").fetchall()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        out.append(
            {
                "ts": str(item.get("ts") or ""),
                "source": "agent",
                "agent": str(item.get("agent") or ""),
                "project": str(item.get("agent") or ""),
                "model": str(item.get("served_model") or item.get("requested_model") or ""),
                "provider": str(item.get("served_provider") or item.get("requested_provider") or ""),
                "kind": str(item.get("kind") or "chat"),
                "input_tokens": _as_int(item.get("prompt_tokens")),
                "output_tokens": _as_int(item.get("completion_tokens")),
                "cache_read_tokens": _as_int(item.get("cache_read_tokens")),
                "cache_write_tokens": _as_int(item.get("cache_write_tokens")),
                "cost_usd": round(_as_float(item.get("cost_usd")), 8),
                "run_id": str(item.get("run_id") or f"usage-{item.get('id')}"),
                "status": str(item.get("status") or "ok"),
            }
        )
    return out


def all_spend_rows(home: Path, *, ingest: bool = True) -> list[dict[str, Any]]:
    if ingest:
        ingest_captain_spend(home)
    rows = _agent_rows(home)
    seen = {str(row.get("run_id") or "") for row in rows if str(row.get("run_id") or "").strip()}
    for item in _read_ledger(home):
        run_id = str(item.get("run_id") or "")
        if run_id and run_id in seen:
            continue
        if run_id:
            seen.add(run_id)
        rows.append(
            {
                "ts": str(item.get("ts") or ""),
                "source": "captain",
                "agent": str(item.get("agent") or "captain"),
                "project": str(item.get("project") or item.get("agent") or "captain"),
                "model": str(item.get("model") or ""),
                "provider": str(item.get("provider") or ""),
                "kind": str(item.get("kind") or "captain"),
                "input_tokens": _as_int(item.get("input_tokens")),
                "output_tokens": _as_int(item.get("output_tokens")),
                "cache_read_tokens": _as_int(item.get("cache_read_tokens")),
                "cache_write_tokens": _as_int(item.get("cache_write_tokens")),
                "cost_usd": round(_as_float(item.get("cost_usd")), 8),
                "run_id": run_id,
                "status": str(item.get("status") or "ok"),
            }
        )
    rows.sort(key=lambda row: str(row.get("ts") or ""), reverse=True)
    return rows


def _empty_bucket() -> dict[str, Any]:
    return {
        "cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "events": 0,
        "by_source": {"agent": 0.0, "captain": 0.0},
        "by_agent": {},
        "by_model": {},
    }


def _add_row(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    cost = _as_float(row.get("cost_usd"))
    bucket["cost_usd"] = round(bucket["cost_usd"] + cost, 8)
    bucket["input_tokens"] += _as_int(row.get("input_tokens"))
    bucket["output_tokens"] += _as_int(row.get("output_tokens"))
    bucket["cache_read_tokens"] += _as_int(row.get("cache_read_tokens"))
    bucket["cache_write_tokens"] += _as_int(row.get("cache_write_tokens"))
    bucket["events"] += 1
    source = str(row.get("source") or "agent")
    bucket["by_source"][source] = round(_as_float(bucket["by_source"].get(source)) + cost, 8)
    agent_key = str(row.get("project") or row.get("agent") or "-")
    model_key = str(row.get("model") or "-")
    agent_slot = bucket["by_agent"].setdefault(
        agent_key,
        {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "source": row.get("source")},
    )
    model_slot = bucket["by_model"].setdefault(
        model_key,
        {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "provider": row.get("provider") or ""},
    )
    for slot in (agent_slot, model_slot):
        slot["cost_usd"] = round(_as_float(slot["cost_usd"]) + cost, 8)
        slot["input_tokens"] += _as_int(row.get("input_tokens"))
        slot["output_tokens"] += _as_int(row.get("output_tokens"))
        slot["cache_read_tokens"] += _as_int(row.get("cache_read_tokens"))
        slot["cache_write_tokens"] += _as_int(row.get("cache_write_tokens"))


def _in_range(row: dict[str, Any], start: date | None, end: date | None) -> bool:
    day = _day_of(str(row.get("ts") or ""))
    if day is None:
        return start is None and end is None
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


def _window_bounds(label: str, today: date | None = None) -> tuple[date | None, date | None]:
    current = today or _today()
    if label == "today":
        return current, current
    if label == "last_7_days":
        return current - timedelta(days=6), current
    if label == "last_30_days":
        return current - timedelta(days=29), current
    return None, None


def summarize(home: Path) -> dict[str, Any]:
    rows = all_spend_rows(home)
    today = _today()
    windows = {}
    compact = {}
    for label in ("today", "last_7_days", "last_30_days", "all_time"):
        start, end = _window_bounds(label, today)
        bucket = _empty_bucket()
        for row in rows:
            if _in_range(row, start, end):
                _add_row(bucket, row)
        windows[label] = bucket
        compact[label] = bucket["cost_usd"]
    return {
        "today": windows["today"],
        "last_7_days": windows["last_7_days"],
        "last_30_days": windows["last_30_days"],
        "all_time": windows["all_time"],
        "compact": {
            "today": compact["today"],
            "last_7_days": compact["last_7_days"],
            "last_30_days": compact["last_30_days"],
            "all_time": compact["all_time"],
        },
        "generated_at": _utc_now().replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


def filter_logs(
    home: Path,
    *,
    start: str = "",
    end: str = "",
    source: str = "all",
    agent: str = "",
) -> dict[str, Any]:
    start_day = parse_day(start) if start else None
    end_day = parse_day(end) if end else None
    if start_day and end_day and start_day > end_day:
        raise ValueError("from date must be on or before to date")
    source_key = (source or "all").strip().lower() or "all"
    if source_key not in {"all", "agent", "captain"}:
        raise ValueError("source must be all, agent, or captain")
    agent_key = (agent or "").strip()
    rows = []
    totals = _empty_bucket()
    for row in all_spend_rows(home):
        if source_key != "all" and row.get("source") != source_key:
            continue
        if agent_key and agent_key not in {str(row.get("agent") or ""), str(row.get("project") or "")}:
            continue
        if not _in_range(row, start_day, end_day):
            continue
        rows.append(row)
        _add_row(totals, row)
    return {
        "from": start_day.isoformat() if start_day else "",
        "to": end_day.isoformat() if end_day else "",
        "source": source_key,
        "agent": agent_key,
        "totals": totals,
        "logs": rows,
        "count": len(rows),
    }


CSV_FIELDS = [
    "ts",
    "source",
    "agent",
    "project",
    "model",
    "provider",
    "kind",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "run_id",
    "status",
]


def logs_csv(payload: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    for row in payload.get("logs") or []:
        writer.writerow({key: row.get(key, "") for key in CSV_FIELDS})
    totals = payload.get("totals") or {}
    writer.writerow(
        {
            "ts": "",
            "source": "total",
            "agent": "",
            "project": "",
            "model": "",
            "provider": "",
            "kind": "",
            "input_tokens": totals.get("input_tokens", 0),
            "output_tokens": totals.get("output_tokens", 0),
            "cache_read_tokens": totals.get("cache_read_tokens", 0),
            "cache_write_tokens": totals.get("cache_write_tokens", 0),
            "cost_usd": totals.get("cost_usd", 0),
            "run_id": "",
            "status": f"events={totals.get('events', 0)}",
        }
    )
    return buffer.getvalue()
