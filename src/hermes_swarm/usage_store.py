"""SQLite usage and telemetry for the swarm panel."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_DAILY_MEDIA_CAP_USD = 2.0


def _db_path(home: Path) -> Path:
    return home / "swarm-bot" / "usage.db"


def _connect(home: Path) -> sqlite3.Connection:
    path = _db_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    _ensure_schema(connection)
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            agent TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'chat',
            requested_provider TEXT NOT NULL DEFAULT '',
            served_provider TEXT NOT NULL DEFAULT '',
            requested_model TEXT NOT NULL DEFAULT '',
            served_model TEXT NOT NULL DEFAULT '',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            images INTEGER NOT NULL DEFAULT 0,
            video_seconds REAL NOT NULL DEFAULT 0,
            cost_usd REAL,
            cost_estimated INTEGER NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ok',
            error TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            model_mismatch INTEGER NOT NULL DEFAULT 0,
            retries INTEGER NOT NULL DEFAULT 0,
            http_503 INTEGER NOT NULL DEFAULT 0,
            skills_snapshot TEXT NOT NULL DEFAULT '',
            cache_read_tokens INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);
        CREATE INDEX IF NOT EXISTS idx_usage_agent ON usage_events(agent);
        CREATE TABLE IF NOT EXISTS usage_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    existing = {str(row[1]) for row in connection.execute("pragma table_info(usage_events)")}
    for name, declaration in (
        ("retries", "INTEGER NOT NULL DEFAULT 0"),
        ("http_503", "INTEGER NOT NULL DEFAULT 0"),
        ("skills_snapshot", "TEXT NOT NULL DEFAULT ''"),
        ("cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in existing:
            connection.execute(f"alter table usage_events add column {name} {declaration}")
    connection.commit()


def settings_path(home: Path) -> Path:
    return home / "swarm-bot" / "usage-settings.json"


def daily_media_cap_usd(home: Path) -> float:
    path = settings_path(home)
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("daily_media_cap_usd") is not None:
                return float(payload["daily_media_cap_usd"])
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
    return DEFAULT_DAILY_MEDIA_CAP_USD


def save_usage_settings(home: Path, **values: Any) -> dict[str, Any]:
    path = settings_path(home)
    current: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except (OSError, json.JSONDecodeError):
            current = {}
    current.update(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return current


def record_event(home: Path | None, event: dict[str, Any]) -> None:
    if home is None:
        return
    ts = str(event.get("ts") or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"))
    cost = event.get("cost_usd")
    try:
        cost_value = float(cost) if cost is not None and str(cost).strip() else None
    except ValueError:
        cost_value = None
    row = (
        ts,
        str(event.get("agent") or ""),
        str(event.get("kind") or "chat"),
        str(event.get("requested_provider") or ""),
        str(event.get("served_provider") or ""),
        str(event.get("requested_model") or ""),
        str(event.get("served_model") or ""),
        int(event.get("prompt_tokens") or 0),
        int(event.get("completion_tokens") or 0),
        int(event.get("images") or 0),
        float(event.get("video_seconds") or 0),
        cost_value,
        1 if event.get("cost_estimated") else 0,
        float(event.get("duration_ms") or 0),
        str(event.get("status") or "ok"),
        str(event.get("error") or "")[:500],
        str(event.get("run_id") or ""),
        1 if event.get("model_mismatch") else 0,
        int(event.get("retries") or 0),
        int(event.get("http_503") or 0),
        str(event.get("skills_snapshot") or "")[:4000],
        int(event.get("cache_read_tokens") or event.get("cache_read") or 0),
        int(event.get("cache_write_tokens") or event.get("cache_write") or 0),
    )
    with _connect(home) as connection:
        connection.execute(
            """
            INSERT INTO usage_events (
                ts, agent, kind, requested_provider, served_provider, requested_model, served_model,
                prompt_tokens, completion_tokens, images, video_seconds, cost_usd, cost_estimated,
                duration_ms, status, error, run_id, model_mismatch, retries, http_503, skills_snapshot,
                cache_read_tokens, cache_write_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )
        connection.commit()


def _since(days: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def overview(home: Path) -> dict[str, Any]:
    with _connect(home) as connection:
        windows = {}
        for label, days in (("today", 1), ("last_7_days", 7), ("last_30_days", 30)):
            since = _since(days)
            total = connection.execute(
                "select coalesce(sum(cost_usd), 0) from usage_events where ts >= ? and cost_usd is not null",
                (since,),
            ).fetchone()[0]
            by_provider = connection.execute(
                """
                select served_provider, coalesce(sum(cost_usd), 0)
                from usage_events where ts >= ? and cost_usd is not null
                group by served_provider order by 2 desc
                """,
                (since,),
            ).fetchall()
            by_model = connection.execute(
                """
                select served_model, coalesce(sum(cost_usd), 0)
                from usage_events where ts >= ? and cost_usd is not null
                group by served_model order by 2 desc limit 40
                """,
                (since,),
            ).fetchall()
            by_agent = connection.execute(
                """
                select agent, coalesce(sum(cost_usd), 0)
                from usage_events where ts >= ? and cost_usd is not null
                group by agent order by 2 desc
                """,
                (since,),
            ).fetchall()
            windows[label] = {
                "total_usd": round(float(total or 0), 6),
                "by_provider": {str(row[0] or "-"): round(float(row[1] or 0), 6) for row in by_provider},
                "by_model": {str(row[0] or "-"): round(float(row[1] or 0), 6) for row in by_model},
                "by_agent": {str(row[0] or "-"): round(float(row[1] or 0), 6) for row in by_agent},
            }
    return {
        "overview": windows,
        "daily_media_cap_usd": daily_media_cap_usd(home),
        "media_spend_today_usd": _media_spend_since(home, _since(1)),
    }


def _media_spend_since(home: Path, since: str) -> float:
    with _connect(home) as connection:
        row = connection.execute(
            """
            select coalesce(sum(cost_usd), 0) from usage_events
            where ts >= ? and kind in ('image', 'video') and cost_usd is not null
            """,
            (since,),
        ).fetchone()
    return round(float(row[0] or 0), 6)


def media_cap_ok(home: Path, estimate_usd: float) -> tuple[bool, str]:
    cap = daily_media_cap_usd(home)
    spent = _media_spend_since(home, _since(1))
    if spent + estimate_usd > cap + 1e-9:
        return False, f"Daily media cap ${cap:g} would be exceeded (spent ${spent:g} today)."
    return True, ""


def telemetry(
    home: Path,
    *,
    agent: str = "",
    provider: str = "",
    kind: str = "",
    since: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses = []
    args: list[Any] = []
    if since:
        clauses.append("ts >= ?")
        args.append(since)
    if agent:
        clauses.append("agent = ?")
        args.append(agent)
    if provider:
        clauses.append("served_provider = ?")
        args.append(provider)
    if kind:
        clauses.append("kind = ?")
        args.append(kind)
    where = f"where {' and '.join(clauses)}" if clauses else ""
    query = f"select * from usage_events {where} order by id desc limit ?"
    args.append(max(1, min(limit, 2000)))
    with _connect(home) as connection:
        rows = connection.execute(query, args).fetchall()
    return [dict(row) for row in rows]


def export_csv(home: Path, **filters: Any) -> str:
    rows = telemetry(home, limit=int(filters.get("limit") or 5000), **{k: v for k, v in filters.items() if k != "limit"})
    buffer = io.StringIO()
    fields = [
        "ts",
        "agent",
        "kind",
        "requested_provider",
        "served_provider",
        "requested_model",
        "served_model",
        "prompt_tokens",
        "completion_tokens",
        "images",
        "video_seconds",
        "cost_usd",
        "cost_estimated",
        "duration_ms",
        "status",
        "error",
        "run_id",
        "model_mismatch",
        "retries",
        "http_503",
        "skills_snapshot",
        "cache_read_tokens",
        "cache_write_tokens",
    ]
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in fields})
    return buffer.getvalue()