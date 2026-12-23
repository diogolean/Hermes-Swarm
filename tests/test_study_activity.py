import time
from pathlib import Path

from hermes_swarm.study_activity import (
    clear_study,
    deploy_should_skip_bot_restart,
    reconcile_stale_study,
    study_is_live,
    touch_study,
)


def test_stale_running_state_is_cleared(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    state = {"state": "running"}
    reason = reconcile_stale_study(home, state)
    assert "stale" in reason
    assert state["state"] == "idle"


def test_fresh_heartbeat_counts_as_live(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    touch_study(home, phase="vision", detail="2/10")
    state = {"state": "running"}
    assert study_is_live(home, state)
    skip, note = deploy_should_skip_bot_restart(home)
    assert skip is True
    assert "heartbeat" in note
    clear_study(home)


def test_expired_heartbeat_allows_restart(tmp_path: Path):
    home = tmp_path / "hermes"
    home.mkdir()
    touch_study(home)
    path = home / "swarm-bot" / "ui-reverse-study-heartbeat.json"
    payload = path.read_text(encoding="utf-8")
    import json

    data = json.loads(payload)
    data["updated_at"] = time.time() - 500
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    skip, _ = deploy_should_skip_bot_restart(home)
    assert skip is False