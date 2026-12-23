from hermes_swarm.usage_store import overview, record_event, telemetry


def test_usage_round_trip(tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    record_event(
        home,
        {
            "agent": "ui-reverse",
            "kind": "chat",
            "requested_model": "gemini-4-hydrogen",
            "served_model": "gemini-4-hydrogen",
            "served_provider": "gemini",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cost_usd": "0.01",
            "cost_estimated": False,
            "duration_ms": 1200,
        },
    )
    rows = telemetry(home, agent="ui-reverse", limit=5)
    assert len(rows) == 1
    assert rows[0]["served_model"] == "gemini-4-hydrogen"
    summary = overview(home)
    assert summary["overview"]["today"]["total_usd"] >= 0.01