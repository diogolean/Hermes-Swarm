"""Swarm plans, the config script, and the panel swarm endpoints."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.swarm import (
    BLOCKED_ASSIGNEE,
    VERIFIER_MODEL_GAP,
    WORKER_MODEL,
    SwarmError,
    fanout_call,
    open_swarm,
    parse_swarm_goal,
    plan_from_decomposition,
    public_swarm,
    reject_blocked,
)


DSML = '< | | DSML | | calls>< | | DSML | | invoke name="bash"></ | | DSML | | invoke></ | | DSML | | calls>'


def test_parse_and_small_plan():
    assert parse_swarm_goal("hello") is None
    assert parse_swarm_goal("/swarm compare the notes") == "compare the notes"
    try:
        parse_swarm_goal("/swarm")
    except SwarmError as exc:
        assert "Usage" in str(exc)
    else:
        raise AssertionError("empty swarm should fail")
    plan = plan_from_decomposition("compare the notes", "research", {})
    assert len(plan["workers"]) == 2
    assert len(plan["workers"]) <= 3
    assert all(item["model"] == WORKER_MODEL for item in plan["workers"])
    assert all(item["profile"] != BLOCKED_ASSIGNEE for item in plan["workers"])
    call = fanout_call({**plan, "group": "swarm-test"})
    assert call["tasks"]
    assert len({task["group"] for task in call["tasks"]}) == 1
    assert call["tasks"][0]["output_schema"]["required"] == ["summary"]


def test_best_of_n_needs_a_test_and_stays_small():
    bare = plan_from_decomposition("ship it", "developer", {"best_of_n": 3, "workers": [{"title": "A", "goal": "A", "profile": "developer"}]})
    assert bare["best_of_n"] == 0
    wide = plan_from_decomposition(
        "ship it",
        "developer",
        {"best_of_n": 4, "test_command": "pytest -q", "workers": [{"title": "A", "goal": "A", "profile": "developer"}]},
    )
    assert wide["best_of_n"] == 0
    assert len(wide["workers"]) == 1
    paired = plan_from_decomposition(
        "ship it",
        "developer",
        {"best_of_n": 2, "test_command": "pytest -q", "workers": [{"title": "A", "goal": "A", "profile": "developer"}]},
    )
    assert paired["best_of_n"] == 2
    assert len(paired["workers"]) == 2
    assert "pytest -q" in paired["workers"][0]["context"]


def test_analysis_workers_use_their_own_model_and_skip_delegate():
    plan = plan_from_decomposition(
        "compare the notes",
        "research",
        {
            "workers": [
                {"title": "Tools", "goal": "Edit the file", "profile": "developer", "tools": True, "model": "gemini-2.5-flash"},
                {"title": "Read", "goal": "Summarize", "profile": "research", "tools": False, "model": "gemini-2.5-flash", "provider": "gemini"},
            ]
        },
        verifier_model="gemini-2.5-flash",
    )
    assert plan["workers"][0]["tools"] is True
    assert plan["workers"][0]["model"] == "deepseek-flash"
    assert plan["workers"][1]["tools"] is False
    assert plan["workers"][1]["model"] == "gemini-2.5-flash"
    assert plan["verifier"]["model"] == "gemini-2.5-flash"
    call = fanout_call({**plan, "group": "swarm-mix"})
    assert len(call["tasks"]) == 1
    assert "deepseek-flash" in call["tasks"][0]["context"]


def test_captain_is_rejected_and_dsml_is_hidden(tmp_path: Path):
    try:
        reject_blocked({"tasks": [{"assignee": BLOCKED_ASSIGNEE, "goal": "no"}]})
    except SwarmError as exc:
        assert BLOCKED_ASSIGNEE in str(exc)
    else:
        raise AssertionError("captain assignee should fail")
    try:
        plan_from_decomposition("no", "general", {"workers": [{"title": "x", "goal": "x", "profile": BLOCKED_ASSIGNEE}]})
    except SwarmError:
        pass
    else:
        raise AssertionError("captain worker should fail")
    record = open_swarm(tmp_path, "research", "compare the notes", {})
    record["workers"][0]["log"] = DSML
    record["workers"][0]["output"] = DSML
    shown = public_swarm(record)
    assert "DSML" not in json.dumps(shown)
    assert shown["workers"][0]["log"] == "Tool call"
    assert shown["verifier"]["model_gap"] is False
    assert shown["workers"][0]["tools"] is True
    assert "delegate_task" in VERIFIER_MODEL_GAP


def _config_script():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "herdz-swarm-config.py"
    spec = importlib.util.spec_from_file_location("herdz_swarm_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_config_script_is_idempotent_and_skips_captain(tmp_path: Path, monkeypatch):
    apply_home = _config_script().apply_home

    home = tmp_path / "hermes"
    (home / "profiles" / "research").mkdir(parents=True)
    (home / "profiles" / "developer").mkdir(parents=True)
    (home / "profiles" / "captain-first-mate").mkdir(parents=True)
    (home / "profiles" / "search-atlas-priority").mkdir(parents=True)
    research = home / "profiles" / "research" / "config.yaml"
    research.write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    os.chmod(research, 0o600)
    developer = home / "profiles" / "developer" / "config.yaml"
    developer.write_text("delegation:\n  orchestrator_enabled: true\n  max_spawn_depth: 2\n", encoding="utf-8")
    captain = home / "profiles" / "captain-first-mate" / "config.yaml"
    captain.write_text("delegation:\n  max_spawn_depth: 9\n", encoding="utf-8")
    before = captain.read_bytes()
    (home / "config.yaml").write_text("delegation:\n  max_concurrent_children: 2\n", encoding="utf-8")
    (home / "profiles" / "search-atlas-priority" / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERDZ_SWARM_VERIFIER_MODEL", "deepseek-v4-pro")
    notes = apply_home(home, verifier_model="deepseek-v4-pro")
    assert captain.read_bytes() == before
    assert any("verifier" in line.lower() or "delegate_task" in line for line in notes)
    import yaml

    root = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert root["delegation"]["max_concurrent_children"] == 3
    assert root["delegation"]["max_spawn_depth"] == 1
    assert root["delegation"]["max_iterations"] == 50
    assert root["delegation"]["child_timeout_seconds"] == 600
    assert root["delegation"]["subagent_auto_approve"] is False
    assert root["kanban"]["max_in_progress"] == 2
    assert root["kanban"]["max_in_progress_per_profile"] == 1
    assert root["kanban"]["dispatch_profiles"] == [
        "general",
        "research",
        "developer",
        "automation",
        "media",
        "ui-reverse",
        "search-atlas-priority",
    ]
    assert BLOCKED_ASSIGNEE not in root["kanban"]["dispatch_profiles"]
    assert root["herdz"]["swarm"]["verifier_model"] == "deepseek-v4-pro"
    researched = yaml.safe_load(research.read_text(encoding="utf-8"))
    assert researched["memory"]["memory_enabled"] is True
    assert researched["delegation"]["max_spawn_depth"] == 1
    assert research.stat().st_mode & 0o777 == 0o600
    developed = yaml.safe_load(developer.read_text(encoding="utf-8"))
    assert developed["delegation"]["max_spawn_depth"] == 2
    assert developed["delegation"]["orchestrator_enabled"] is True
    again = apply_home(home, verifier_model="deepseek-v4-pro")
    assert any(line.startswith("unchanged") for line in again)
    assert captain.read_bytes() == before
    backup = home / "config.yaml.herdz-swarm.bak"
    assert backup.is_file()


def test_council_members_do_not_see_each_other_and_stay_capped():
    import threading
    import time

    from hermes_swarm.council import run_council

    current = {"n": 0, "max": 0}
    lock = threading.Lock()
    seen = []

    def complete(provider, model, messages):
        text = messages[-1]["content"]
        if "You are the only judge" not in text:
            assert "answer-" not in text
            with lock:
                current["n"] += 1
                current["max"] = max(current["max"], current["n"])
            time.sleep(0.05)
            with lock:
                current["n"] -= 1
            seen.append(model)
            return {"text": f"answer-{model}", "prompt_tokens": 4, "completion_tokens": 3, "cost": "0"}
        return {
            "text": '{"agreements":["shared"],"disagreements":["split"],"answer":"the reconciled answer"}',
            "prompt_tokens": 8,
            "completion_tokens": 5,
            "cost": "0.01",
        }

    members = [{"provider": "deepseek", "id": f"m{index}", "label": f"M{index}"} for index in range(5)]
    record = run_council("What is safer?", members, {"provider": "deepseek", "id": "judge", "label": "Judge"}, complete)
    assert current["max"] <= 3
    assert len(record["members"]) == 5
    assert record["judge"]["agreements"] == ["shared"]
    assert record["judge"]["disagreements"] == ["split"]
    assert record["judge"]["output"] == "the reconciled answer"
    assert "DSML" not in json.dumps(record)


def test_panel_swarm_round_trip(tmp_path: Path):
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    directory.hermes_home = tmp_path
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=tmp_path,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(path: str, payload: dict | None = None, cookie: str = "", method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read().decode()), response.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}"), ""

    status, _body, cookie = call("/api/login", {"username": "diogo", "password": "ui-pass"}, method="POST")
    assert status == 200
    token = cookie.split(";", 1)[0]
    status, body, _cookie = call(
        "/api/chat",
        {"agent": "research", "message": "/swarm compare the notes", "session": "panel:research"},
        cookie=token,
        method="POST",
    )
    assert status == 200, body
    assert "DSML" not in body["reply"]
    assert "[[herdz-swarm:" in body["reply"]
    status, listed, _cookie = call("/api/swarms?agent=research", cookie=token)
    assert status == 200
    assert listed["swarms"]
    swarm_id = listed["swarms"][0]["id"]
    status, one, _cookie = call(f"/api/swarm?id={swarm_id}", cookie=token)
    assert status == 200
    assert one["swarm"]["workers"]
    assert BLOCKED_ASSIGNEE not in json.dumps(one)
