"""Captain Results, Queue, and model catalog routing."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_swarm.captain_cockpit import queue_view
from hermes_swarm.captain_supervisor import results_today, set_model


def test_results_include_ready_state_projects(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    work = tmp_path / "workspaces" / "clearrate-ai"
    work.mkdir(parents=True)
    (work / "index.html").write_text("<html><body>ready</body></html>\n", encoding="utf-8")
    captain = work / ".captain"
    captain.mkdir()
    (captain / "state.json").write_text(
        json.dumps(
            {
                "title": "ClearRate AI",
                "status": "ready",
                "summary": "Ship candidate",
                "cost_usd": 0.42,
                "updated_at": "2026-12-25T12:00:00Z",
                "verification": "Playwright passed",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    payload = results_today(home, scope="all")
    row = next(item for item in payload["results"] if item["id"] == "workspace:clearrate-ai")
    assert row["title"] == "ClearRate AI"
    assert row["status"] == "ready"
    assert row["cost_usd"] == 0.42
    assert row["preview_url"] == "/api/captain/preview/clearrate-ai/"
    assert "Playwright passed" in row["verification"]


def test_queue_separates_active_jobs_from_idle_workspaces(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    idle = tmp_path / "workspaces" / "loan-calc"
    idle.mkdir(parents=True)
    (idle / "index.html").write_text("<html><body>loan</body></html>\n", encoding="utf-8")
    (idle / ".captain").mkdir()
    (idle / ".captain" / "state.json").write_text(json.dumps({"title": "Loan Calc", "status": "ready", "summary": "Done"}), encoding="utf-8")
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    payload = queue_view(home)
    assert payload["active"] == []
    assert payload["count"] == 0
    names = {row["id"] for row in payload["idle"]}
    assert "loan-calc" in names
    ready = next(row for row in payload["idle"] if row["id"] == "loan-calc")
    assert ready["status"] == "ready"
    assert "standing by" not in json.dumps(payload)


def test_captain_model_accepts_catalog_ids(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    switched = set_model(home, "anthropic/claude-sonnet-4")
    assert switched["active_model"] == "anthropic/claude-sonnet-4"
