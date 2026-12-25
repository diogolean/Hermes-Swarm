"""Unified cost aggregation, calendar filters, CSV export, and Captain ingest."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.costs import DEFAULT_WORKSPACE_ROOT, filter_logs, ingest_captain_spend, logs_csv, summarize, workspace_roots
from hermes_swarm.usage_store import record_event


def _stamp(days_ago: int = 0) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _day(days_ago: int = 0) -> str:
    now = datetime.now(ZoneInfo("America/Sao_Paulo"))
    return (now - timedelta(days=days_ago)).date().isoformat()


def test_default_workspace_root_is_live_vps_path(monkeypatch):
    monkeypatch.delenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("HERDZ_CAPTAIN_WORKSPACES", raising=False)
    roots = [str(path) for path in workspace_roots()]
    assert DEFAULT_WORKSPACE_ROOT == "/srv/hermes/captain-workspaces"
    assert DEFAULT_WORKSPACE_ROOT in roots


def test_summary_unifies_agent_and_captain_spend(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    workspace = tmp_path / "workspaces" / "lean-calc"
    (workspace / ".swarm").mkdir(parents=True)
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    record_event(
        home,
        {
            "ts": _stamp(0),
            "agent": "developer",
            "served_model": "deepseek-flash",
            "served_provider": "deepseek",
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "cache_read_tokens": 10,
            "cache_write_tokens": 2,
            "cost_usd": 0.12,
        },
    )
    record_event(
        home,
        {
            "ts": _stamp(10),
            "agent": "research",
            "served_model": "deepseek-flash",
            "served_provider": "deepseek",
            "prompt_tokens": 20,
            "completion_tokens": 5,
            "cost_usd": 0.03,
        },
    )
    (workspace / ".swarm" / "cost.json").write_text(
        json.dumps(
            {
                "run_id": "run-lean-1",
                "ts": _stamp(0),
                "project": "lean-calc",
                "model": "deepseek/deepseek-v4-flash",
                "provider": "deepseek",
                "tokens": {"input": 50, "output": 10, "cache_read": 4, "cache_write": 1},
                "cost_usd": 0.07,
            }
        ),
        encoding="utf-8",
    )
    summary = summarize(home)
    assert summary["today"]["cost_usd"] == 0.19
    assert summary["today"]["by_source"]["agent"] == 0.12
    assert summary["today"]["by_source"]["captain"] == 0.07
    assert summary["today"]["input_tokens"] == 150
    assert summary["today"]["cache_read_tokens"] == 14
    assert summary["last_7_days"]["cost_usd"] == 0.19
    assert summary["last_30_days"]["cost_usd"] == 0.22
    assert summary["all_time"]["cost_usd"] == 0.22
    assert "developer" in summary["today"]["by_agent"]
    assert "lean-calc" in summary["today"]["by_agent"]
    assert "deepseek/deepseek-v4-flash" in summary["all_time"]["by_model"]


def test_captain_ingest_is_idempotent(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    workspace = tmp_path / "cloud"
    (workspace / ".swarm").mkdir(parents=True)
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(workspace))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    (workspace / ".swarm" / "cost.json").write_text(
        json.dumps({"run_id": "same-run", "cost_usd": 0.5, "tokens": {"input": 9, "output": 1}, "model": "deepseek/deepseek-v4-flash"}),
        encoding="utf-8",
    )
    first = ingest_captain_spend(home)
    second = ingest_captain_spend(home)
    assert first["added"] == 1
    assert second["added"] == 0
    ledger = (home / "swarm-bot" / "captain-spend.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(ledger) == 1
    summary = summarize(home)
    assert summary["all_time"]["cost_usd"] == 0.5
    assert summary["all_time"]["by_source"]["captain"] == 0.5


def test_duplicate_run_id_is_not_counted_twice(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    workspace = tmp_path / "cloud" / "ztype-shooter"
    (workspace / ".swarm").mkdir(parents=True)
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "cloud"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    record_event(home, {"ts": _stamp(0), "agent": "captain", "run_id": "shared-run", "cost_usd": 0.19, "served_model": "deepseek-flash"})
    (workspace / ".swarm" / "cost.json").write_text(
        json.dumps({"run_id": "shared-run", "cost_usd": 0.19, "project": "ztype-shooter"}),
        encoding="utf-8",
    )
    summary = summarize(home)
    assert summary["all_time"]["cost_usd"] == 0.19
    assert summary["all_time"]["events"] == 1


def test_calendar_range_and_csv_export(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "none"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    record_event(home, {"ts": _stamp(0), "agent": "developer", "cost_usd": 0.2, "prompt_tokens": 8, "completion_tokens": 2, "served_model": "deepseek-flash"})
    record_event(home, {"ts": _stamp(3), "agent": "research", "cost_usd": 0.4, "prompt_tokens": 3, "completion_tokens": 1, "served_model": "deepseek-flash"})
    today = filter_logs(home, start=_day(0), end=_day(0), source="agent")
    assert today["count"] == 1
    assert today["totals"]["cost_usd"] == 0.2
    week = filter_logs(home, start=_day(6), end=_day(0), source="all")
    assert week["count"] == 2
    csv_text = logs_csv(week)
    assert "source,agent,project,model" in csv_text.splitlines()[0] or csv_text.startswith("ts,source,agent")
    assert "developer" in csv_text
    assert "research" in csv_text
    assert "total" in csv_text


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_cost_api_summary_logs_and_csv(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "none"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    record_event(home, {"ts": _stamp(0), "agent": "developer", "cost_usd": 0.11, "prompt_tokens": 11, "completion_tokens": 3, "served_model": "deepseek-flash"})
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    cookie = _login(port)

    def call(path: str):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Cookie": cookie})
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.read(), response.headers.get("Content-Type")

    status, body, _ = call("/api/costs/summary")
    assert status == 200
    payload = json.loads(body.decode())
    assert payload["today"]["cost_usd"] >= 0.11
    assert "compact" in payload
    status, body, _ = call(f"/api/costs/logs?from={_day(0)}&to={_day(0)}&source=agent&format=json")
    logs = json.loads(body.decode())
    assert logs["count"] == 1
    assert logs["totals"]["cost_usd"] == 0.11
    status, body, content_type = call(f"/api/costs/logs?from={_day(0)}&to={_day(0)}&format=csv")
    assert status == 200
    assert "text/csv" in (content_type or "")
    assert b"developer" in body
    try:
        call("/api/costs/summary")
    finally:
        server.shutdown()


def test_today_counts_utc_nextday_still_on_sao_paulo_evening(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_TZ", "America/Sao_Paulo")
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "none"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    frozen = datetime(2026, 12, 25, 0, 10, tzinfo=timezone.utc).astimezone(ZoneInfo("America/Sao_Paulo"))
    monkeypatch.setattr("hermes_swarm.costs._now", lambda: frozen)
    record_event(
        home,
        {
            "ts": "2026-12-25T00:05:00Z",
            "agent": "developer",
            "served_model": "deepseek-flash",
            "cost_usd": 0.22,
            "prompt_tokens": 10,
            "completion_tokens": 2,
        },
    )
    summary = summarize(home)
    assert frozen.date().isoformat() == "2026-12-24"
    assert summary["today"]["cost_usd"] == 0.22
    logs = filter_logs(home, start="2026-12-24", end="2026-12-24", source="agent")
    assert logs["count"] == 1
    assert logs["totals"]["cost_usd"] == 0.22
    next_day = filter_logs(home, start="2026-12-25", end="2026-12-25", source="agent")
    assert next_day["count"] == 0


def test_cost_api_requires_login(tmp_path: Path):
    home = tmp_path / "hermes"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/costs/summary", timeout=5)
        raise AssertionError("expected 401")
    except urllib.error.HTTPError as exc:
        assert exc.code == 401
    finally:
        server.shutdown()
