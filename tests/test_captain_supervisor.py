"""Captain context handoff, model failover, watchdog, results, and reload."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_swarm.captain_cockpit import load_state, status
from hermes_swarm.captain_supervisor import (
    FAILOVER_MODEL,
    PRIMARY_MODEL,
    PRO_MODEL,
    alerts_view,
    handle_failure,
    handoff,
    read_omp_context,
    record_restart,
    recovery_probe,
    reload_captain,
    results_today,
    set_model,
    telemetry,
    watchdog,
)


def _write_jsonl(root: Path, tokens: int, window: int = 128000) -> Path:
    folder = root / ".omp" / "sessions"
    folder.mkdir(parents=True)
    path = folder / "active.jsonl"
    path.write_text(
        json.dumps({"type": "usage", "totalTokens": tokens, "contextWindow": window}) + "\n",
        encoding="utf-8",
    )
    return path


def test_omp_jsonl_context_pct(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    _write_jsonl(captain_home, 64000, 128000)
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    ctx = read_omp_context(home)
    assert ctx["context_tokens"] == 64000
    assert ctx["context_window"] == 128000
    assert ctx["context_pct"] == 0.5
    payload = status(home)
    assert payload["context"]["context_pct"] == 0.5
    assert payload["telemetry"]["context_pct"] == 0.5


def test_auto_handoff_writes_fresh_session_summary(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    captain_home.mkdir()
    (captain_home / "CAPTAIN.md").write_text("# Captain\n", encoding="utf-8")
    _write_jsonl(captain_home, 110000, 128000)
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    payload = status(home)
    handoff_path = captain_home / "handoff.md"
    assert handoff_path.is_file()
    text = handoff_path.read_text(encoding="utf-8")
    assert "without --continue" in text
    assert "CAPTAIN.md" in text
    assert len(text) <= 2500
    assert payload["last_handoff"]
    again = handoff(home, reason="manual")
    assert again["restart"]["continue"] is False
    assert "--continue" not in again["restart"]["command"]


def test_warm_cache_compacts_idle_high_context(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    _write_jsonl(captain_home, 90000, 128000)
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    monkeypatch.setenv("HERDZ_CAPTAIN_WARM_CACHE", "1")
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    from hermes_swarm.captain_supervisor import maybe_warm_cache

    payload = maybe_warm_cache(home)
    assert payload is not None
    assert payload["ok"] is True
    assert load_state(home)["last_compact_at"]


def test_model_switch_and_failover_quota_recovery(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    switched = set_model(home, PRO_MODEL)
    assert switched["active_model"] == PRO_MODEL
    stalled = handle_failure(home, "upstream 503 stall")
    assert stalled["action"] == "failover"
    assert stalled["continue"] is True
    assert load_state(home)["active_model"] == FAILOVER_MODEL
    quota = handle_failure(home, "quota exhausted")
    assert quota["action"] == "pause"
    assert quota["failover"] is False
    assert load_state(home)["lanes_paused"] is True
    recovered = recovery_probe(home, healthy=True, active_turn=False)
    assert recovered["switched"] is True
    assert recovered["active_model"] == PRIMARY_MODEL
    blocked = set_model(home, PRO_MODEL)
    held = recovery_probe(home, healthy=True, active_turn=True)
    assert held["switched"] is False
    assert held["active_model"] == PRO_MODEL
    del blocked


def test_restart_rate_limit_and_watchdog_alert(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    lane = tmp_path / "workspaces" / "demo"
    lane.mkdir(parents=True)
    (lane / ".captain-status.json").write_text(
        json.dumps({"name": "demo", "status": "failed", "updated_at": "2026-12-24T12:00:00Z", "prompt": "ship it"}),
        encoding="utf-8",
    )
    for _ in range(4):
        assert record_restart(home) is True
    assert record_restart(home) is False
    report = watchdog(home, repair=lambda lane, runner=None: False)
    assert "demo" in report["failed"] or "demo" in report["skipped"]
    alerts = alerts_view(home)["alerts"]
    assert alerts
    assert alerts[0]["text"].startswith("[")
    assert "] " in alerts[0]["text"]
    watchdog(home, repair=lambda lane, runner=None: False)
    assert len(alerts_view(home)["alerts"]) == 1


def test_results_today_and_reload(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    captain_home = tmp_path / "captain-home"
    captain_home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_HOME", str(captain_home))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_TZ", "America/Sao_Paulo")
    done = tmp_path / "workspaces" / "shipped"
    done.mkdir(parents=True)
    (done / ".captain-status.json").write_text(
        json.dumps({"status": "done", "updated_at": "2026-12-25T00:05:00Z", "swarm_id": "swarm-1"}),
        encoding="utf-8",
    )
    monkeypatch.setattr("hermes_swarm.costs._today", lambda: __import__("datetime").date(2026, 12, 24))
    monkeypatch.setattr("hermes_swarm.captain_supervisor._today", lambda: __import__("datetime").date(2026, 12, 24))
    payload = results_today(home)
    ids = {row["id"] for row in payload["results"]}
    assert "workspace:shipped" in ids
    assert "swarm:swarm-1" in ids
    reloaded = reload_captain(home)
    assert reloaded["ok"] is True
    assert (captain_home / "handoff.md").is_file()
    tel = telemetry(home)
    assert "UP" in tel["uptime"]
    assert "tokens_today" in tel


def test_cockpit_shell_has_reload_results_and_model():
    page = (Path(__file__).resolve().parents[1] / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")
    script = (Path(__file__).resolve().parents[1] / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
    assert "Reload" in page
    assert "RESULTS" in page
    assert 'id="captain-model"' in page
    assert "CONFIRM STOP" in script
    assert "/api/captain/reload" in script
    assert "/api/captain/results" in script
    assert "tokens today" in script
    assert "CLOUD GPU ON" in script
