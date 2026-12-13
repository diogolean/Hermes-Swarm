"""DSML tool-call recovery, profile grants, and the agent status summary."""

import json
from pathlib import Path

import pytest

from hermes_swarm.agent_status import summarize
from hermes_swarm.connections import Catalog, Connection, ConnectionError
from hermes_swarm.dsml import NOTICE, display_assistant_text, install_transport_hook, split_dsml
from hermes_swarm.profile_grants import sync_connection
from hermes_swarm.run_log import begin_run, finish_run


FULLWIDTH = """Checking the workspace.

<｜DSML｜tool_calls>
<｜DSML｜invoke name="bash">
<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>
</｜DSML｜invoke>
</｜DSML｜tool_calls>
"""

SPACED = """< | | DSML | | calls>
< | | DSML | | invoke name="bash">
< | | DSML | | parameter name="command" string="true">which gws</ | | DSML | | parameter>
</ | | DSML | | invoke>
</ | | DSML | | calls>"""


def test_fullwidth_dsml_becomes_a_tool_call_and_keeps_the_preamble():
    visible, calls = split_dsml(FULLWIDTH)
    assert "Checking the workspace." in visible
    assert "DSML" not in visible
    assert calls[0]["name"] == "bash"
    assert json.loads(calls[0]["arguments"]) == {"command": "echo hi"}


def test_spaced_dsml_is_parsed_and_a_tool_only_reply_is_not_shown_raw():
    visible, calls = split_dsml(SPACED)
    assert calls[0]["name"] == "bash"
    assert json.loads(calls[0]["arguments"])["command"] == "which gws"
    assert "DSML" not in display_assistant_text(SPACED)
    assert display_assistant_text(SPACED) == NOTICE


def test_string_false_parameters_stay_json():
    text = (
        '<｜DSML｜calls><｜DSML｜invoke name="read_file">'
        '<｜DSML｜parameter name="limit" string="false">5</｜DSML｜parameter>'
        "</｜DSML｜invoke></｜DSML｜calls>"
    )
    _visible, calls = split_dsml(text)
    assert json.loads(calls[0]["arguments"]) == {"limit": 5}


def test_install_hook_is_a_no_op_without_hermes():
    assert install_transport_hook() in {True, False}


def test_completion_text_never_returns_raw_dsml():
    from hermes_swarm.bot_ui import completion_text

    raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": SPACED}}]})
    text = completion_text(raw)
    assert "DSML" not in text
    assert "invoke" not in text


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("approvals:\n  mode: manual\n\nmcp_servers: {}\n", encoding="utf-8")
    captain = home / "profiles" / "captain-first-mate"
    captain.mkdir(parents=True)
    (captain / "config.yaml").write_text("marker: captain-untouched\n", encoding="utf-8")
    developer = home / "profiles" / "developer"
    developer.mkdir()
    (developer / "config.yaml").write_text("marker: developer\nmcp_servers: {}\n", encoding="utf-8")
    return home


def test_remote_grant_lands_in_the_profile_and_skips_captains(tmp_path: Path):
    home = _home(tmp_path)
    captain_before = (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes()
    connection = Connection(
        id="notion",
        title="Notion",
        transport="remote",
        target="https://mcp.notion.com/mcp",
        enabled=True,
        agents=["developer"],
    )
    assert sync_connection(home, connection) is True
    developer = (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")
    general = (home / "config.yaml").read_text(encoding="utf-8")
    assert "https://mcp.notion.com/mcp" in developer
    assert "marker: developer" in developer
    assert "notion" not in general
    assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before
    saved = json.loads((home / "profiles" / "developer" / "mcp.json").read_text(encoding="utf-8"))
    assert saved["mcpServers"]["notion"]["url"] == "https://mcp.notion.com/mcp"
    side = json.loads((home / "profiles" / "developer" / "herdz-grants.json").read_text(encoding="utf-8"))
    assert side["notion"]["enabled"] is True
    connection.enabled = False
    sync_connection(home, connection)
    assert "notion" not in (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")


def test_rest_grant_is_recorded_without_becoming_an_mcp_process(tmp_path: Path):
    home = _home(tmp_path)
    connection = Connection(
        id="billing",
        title="Billing",
        transport="rest",
        target="https://hooks.example/v1",
        enabled=True,
        agents=["developer"],
    )
    sync_connection(home, connection)
    config = (home / "profiles" / "developer" / "config.yaml").read_text(encoding="utf-8")
    assert "hooks.example" not in config
    side = json.loads((home / "profiles" / "developer" / "herdz-grants.json").read_text(encoding="utf-8"))
    assert side["billing"]["transport"] == "rest"


def test_captain_cannot_be_granted_a_connection(tmp_path: Path):
    catalog = Catalog(tmp_path / "connections.json")
    catalog.add_custom({"kind": "remote", "title": "Notion", "url": "https://mcp.notion.com/mcp"})
    with pytest.raises(ConnectionError, match="captain"):
        catalog.set_agents("notion", ["captain-first-mate"])


def test_status_summary_reports_running_error_and_approval(tmp_path: Path):
    home = tmp_path / "home"
    run_id = "a" * 16
    begin_run(home, "developer", run_id, model="deepseek-flash", message="hello")
    rows = summarize(home, ["developer", "captain-first-mate"], [{"agent_id": "research"}])
    assert "captain-first-mate" not in rows
    assert rows["developer"]["running"] is True
    finish_run(home, "developer", run_id, ok=False, error="boom")
    failed = summarize(home, ["developer"], [{"agent_id": "developer", "state": "pending"}])
    assert failed["developer"]["error"] is True
    assert failed["developer"]["approval"] is True
    assert failed["developer"]["running"] is False
