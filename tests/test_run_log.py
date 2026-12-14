from pathlib import Path

from hermes_swarm.run_log import add_step, begin_run, close_tool_step, finish_run, list_runs, load_run, redact


def test_redact_hides_keys_and_bearer_tokens():
    needle = "panel-gateway-key-value"
    text = f"failed with Bearer {needle} and key material abc123xyz"
    cleaned = redact(text, [needle])
    assert needle not in cleaned
    assert "[redacted]" in cleaned


def test_begin_run_keeps_staging_steps_when_model_updates(tmp_path: Path):
    home = tmp_path / "hermes"
    run_id = "b" * 32
    begin_run(home, "general", run_id, message="with files")
    add_step(home, "general", run_id, "staging", "ok", detail="2 files")
    begin_run(home, "general", run_id, model="deepseek-flash", message="with files")
    row = load_run(home, "general", run_id)
    assert row is not None
    assert row["model"] == "deepseek-flash"
    assert len(row["steps"]) == 1
    assert row["steps"][0]["name"] == "staging"


def test_add_step_refreshes_run_index(tmp_path: Path):
    home = tmp_path / "hermes"
    run_id = "c" * 32
    begin_run(home, "general", run_id, model="deepseek-flash", message="hello")
    other_id = "d" * 32
    begin_run(home, "general", other_id, model="deepseek-flash", message="other")
    add_step(home, "general", run_id, "model", "running", detail="still going")
    runs = list_runs(home, "general", limit=5)
    assert runs and runs[0]["id"] == run_id
    assert runs[0]["steps"][-1]["name"] == "model"


def test_run_timeline_persists_steps(tmp_path: Path):
    home = tmp_path / "hermes"
    run_id = "a" * 32
    begin_run(home, "general", run_id, model="deepseek-flash", message="hello")
    add_step(home, "general", run_id, "upload", "ok", detail="1 file")
    add_step(home, "general", run_id, "model", "error", error="Model returned 409: busy")
    finish_run(home, "general", run_id, ok=False, error="Model returned 409: busy")
    row = load_run(home, "general", run_id)
    assert row is not None
    assert row["status"] == "error"
    assert len(row["steps"]) == 2
    runs = list_runs(home, "general", limit=5)
    assert runs and runs[0]["id"] == run_id


def test_close_tool_step_records_duration(tmp_path: Path):
    home = tmp_path / "hermes"
    run_id = "d" * 32
    begin_run(home, "automation", run_id, message="run the code")
    add_step(home, "automation", run_id, "execute_code", "running", detail="print(1)", ms=0)
    close_tool_step(home, "automation", run_id, "execute_code", "ok", started=1_700_000_000, ended=1_700_000_012.4, ms=12400)
    row = load_run(home, "automation", run_id)
    step = row["steps"][0]
    assert step["status"] == "ok"
    assert step["ms"] == 12400
    assert step["started"].endswith("Z")
    assert step["ended"].endswith("Z")