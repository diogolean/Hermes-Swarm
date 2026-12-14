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
    assert not (home / "profiles" / "captain-first-mate" / "config.yaml.herdz-swarm.bak").exists()
    marked = home / "config.yaml"
    marked.write_text(
        "# keep this comment\n# hermes-swarm-provider: begin\nmodel:\n  provider: deepseek\n# hermes-swarm-provider: end\n\ndelegation:\n  max_concurrent_children: 1\n",
        encoding="utf-8",
    )
    apply_home(home, verifier_model="deepseek-v4-pro")
    kept = marked.read_text(encoding="utf-8")
    assert "# keep this comment" in kept
    assert "# hermes-swarm-provider: begin" in kept
    assert "# hermes-swarm-provider: end" in kept
    assert "max_concurrent_children: 3" in kept
    assert captain.read_bytes() == before


def test_config_script_accepts_live_indent_and_edits_general(tmp_path: Path):
    """Root lists may use the key's own indent. general/ has its own file."""
    import yaml

    apply_home = _config_script().apply_home
    home = tmp_path / "hermes"
    (home / "profiles" / "general").mkdir(parents=True)
    (home / "profiles" / "captain-first-mate").mkdir(parents=True)
    root = home / "config.yaml"
    root.write_text(
        "# keep this comment\n"
        "# hermes-swarm-provider: begin\n"
        "model:\n"
        "  provider: deepseek\n"
        "# hermes-swarm-provider: end\n"
        "kanban:\n"
        "  dispatch_in_gateway: true\n"
        "  dispatch_profiles:\n"
        "  - general\n"
        "  - research\n"
        "  max_in_progress: 9\n",
        encoding="utf-8",
    )
    general = home / "profiles" / "general" / "config.yaml"
    general.write_text(
        "delegation:\n"
        "  orchestrator_enabled: false\n"
        "  max_spawn_depth: 4\n",
        encoding="utf-8",
    )
    captain = home / "profiles" / "captain-first-mate" / "config.yaml"
    captain.write_text("delegation:\n  max_spawn_depth: 9\n", encoding="utf-8")
    before = captain.read_bytes()
    cli_home = tmp_path / "with-cli"
    (cli_home / "profiles").mkdir(parents=True)
    cli = cli_home / "config.yaml"
    cli.write_text(
        "platform_toolsets:\n"
        "  cli:\n"
        "  - web\n"
        "  - file\n"
        "  - memory\n"
        "  - terminal\n",
        encoding="utf-8",
    )
    kept = cli_home / "profiles" / "research"
    kept.mkdir()
    (kept / "config.yaml").write_text(
        "platform_toolsets:\n"
        "  api_server:\n"
        "  - web\n"
        "  - spotify\n",
        encoding="utf-8",
    )
    notes = apply_home(home)
    assert captain.read_bytes() == before
    assert not (home / "profiles" / "captain-first-mate" / "config.yaml.herdz-swarm.bak").exists()
    assert (home / "config.yaml.herdz-swarm.bak").is_file()
    text = root.read_text(encoding="utf-8")
    assert "# keep this comment" in text
    assert "# hermes-swarm-provider: begin" in text
    assert "# hermes-swarm-provider: end" in text
    loaded = yaml.safe_load(text)
    assert loaded["kanban"]["dispatch_profiles"] == [
        "general",
        "research",
        "developer",
        "automation",
        "media",
        "ui-reverse",
        "search-atlas-priority",
    ]
    assert loaded["kanban"]["dispatch_in_gateway"] is True
    api = loaded["platform_toolsets"]["api_server"]
    assert "delegation" in api
    assert {"web", "file", "memory"} <= set(api)
    assert api != ["delegation"]
    profile = yaml.safe_load(general.read_text(encoding="utf-8"))
    assert profile["delegation"]["orchestrator_enabled"] is False
    assert profile["delegation"]["max_spawn_depth"] == 1
    assert "delegation" in profile["platform_toolsets"]["api_server"]
    assert "web" in profile["platform_toolsets"]["api_server"]
    assert "kanban" not in profile
    again = apply_home(home)
    assert any(line.startswith("unchanged") for line in again)
    assert captain.read_bytes() == before
    apply_home(cli_home)
    copied = yaml.safe_load(cli.read_text(encoding="utf-8"))
    assert copied["platform_toolsets"]["cli"] == ["web", "file", "memory", "terminal"]
    api_names = copied["platform_toolsets"]["api_server"]
    assert "terminal" in api_names and "browser" in api_names
    assert {"web", "file", "memory", "delegation"} <= set(api_names)
    research = yaml.safe_load((kept / "config.yaml").read_text(encoding="utf-8"))
    assert research["platform_toolsets"]["api_server"] == ["web", "spotify", "delegation"]
    assert any(str(home / "config.yaml") in line for line in notes)


def test_config_script_does_not_write_invalid_yaml(tmp_path: Path, monkeypatch):
    module = _config_script()
    home = tmp_path / "hermes"
    home.mkdir()
    path = home / "config.yaml"
    original = "delegation:\n  max_concurrent_children: 1\n"
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(
        module,
        "edit_config_text",
        lambda *args, **kwargs: "kanban:\n  dispatch_profiles:\n    - general\n  - general\n  max_in_progress: 2\n",
    )
    try:
        module.apply_home(home)
    except SystemExit as exc:
        assert "did not parse" in str(exc)
    else:
        raise AssertionError("invalid YAML was written")
    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name("config.yaml.herdz-swarm.bak").exists()


def test_catalog_reads_root_env_presence_only(tmp_path: Path, monkeypatch):
    from hermes_swarm.council import _env_file_status, connected_providers, models_for

    marker = "sk-herdz-root-env-9f3a"
    monkeypatch.setenv("GEMINI_API_KEY", marker)
    monkeypatch.setenv("GOOGLE_API_KEY", marker)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        f"export DEEPSEEK_API_KEY={marker}\n# GEMINI_API_KEY={marker}\n# GOOGLE_API_KEY={marker}\n",
        encoding="utf-8",
    )
    env.chmod(0o600)
    assert env.stat().st_mode & 0o777 == 0o600
    status = _env_file_status(tmp_path)
    assert set(status.values()) <= {"set", "commented", "empty"}
    assert marker not in status.values()
    assert status["DEEPSEEK_API_KEY"] == "set"
    assert status["GEMINI_API_KEY"] == "commented"
    names = connected_providers(tmp_path)
    assert "deepseek" in names
    assert "gemini" not in names
    public = json.dumps(models_for(tmp_path))
    assert marker not in public
    assert "deepseek-flash" in public


def test_member_answer_reaches_the_judge():
    from hermes_swarm.council import run_council

    seen: list[str] = []

    def complete(provider, model, messages):
        text = messages[-1]["content"]
        seen.append(text)
        if "only judge" in text:
            return {"text": '{"agreements":["shared"],"disagreements":[],"answer":"reconciled"}', "prompt_tokens": 1, "completion_tokens": 1}
        return {"text": "member-says-hello", "prompt_tokens": 2, "completion_tokens": 2}

    record = run_council(
        "What is safer?",
        [{"provider": "deepseek", "id": "deepseek-flash", "label": "Flash"}],
        {"provider": "deepseek", "id": "deepseek-flash", "label": "Judge"},
        complete,
    )
    assert record["members"][0]["output"] == "member-says-hello"
    assert any("member-says-hello" in text for text in seen)


def test_profile_run_suppresses_the_cli_banner(monkeypatch):
    from hermes_swarm.roster import run_profile

    monkeypatch.delenv("HERDZ_PROFILE_RUNNER", raising=False)
    seen: dict[str, list[str]] = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)

        class Done:
            returncode = 0
            stdout = "the answer"
            stderr = ""

        return Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    result = run_profile("research", "compare the notes")
    assert seen["args"][:6] == ["hermes", "-p", "research", "chat", "-Q", "-q"]
    assert result["text"] == "the answer"


def test_repair_restores_terminal_and_browser(tmp_path: Path):
    import yaml

    edit = _config_script().edit_config_text
    original = (
        "platform_toolsets:\n"
        "  cli:\n"
        "  - web\n"
        "  - file\n"
        "  - memory\n"
        "  api_server:\n"
        "  - web\n"
        "  - file\n"
        "  - memory\n"
        "  - delegation\n"
    )
    repaired = edit(original, "automation", root=False, repair_toolsets=True)
    names = yaml.safe_load(repaired)["platform_toolsets"]["api_server"]
    assert "terminal" in names and "browser" in names
    assert {"web", "file", "memory", "delegation"} <= set(names)
    assert "herdz-toolsets" in repaired
    assert edit(repaired, "automation", root=False, repair_toolsets=True) == repaired
    untouched = edit(original, "automation", root=False, repair_toolsets=False)
    plain = yaml.safe_load(untouched)["platform_toolsets"]["api_server"]
    assert "terminal" not in plain
    assert plain == ["web", "file", "memory", "delegation"]


def test_delegate_result_does_not_attach_to_an_older_swarm(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_swarm.swarm import load_swarm, new_swarm, plan_from_decomposition, save_swarm

    plugin = _swarm_plugin()
    plan = plan_from_decomposition("old goal", "general", {})
    old = new_swarm("general", "old goal", plan)
    old["status"] = "thinking"
    old["created"] = 1
    old["session_id"] = "old-session"
    old["workers"][0]["log"] = "old"
    save_swarm(tmp_path, old)
    plugin._load_swarm_plan().mark_swarm_turn(tmp_path, "new-session", "turn-9", "")
    plugin._record_delegate(
        "delegate_task",
        args={"tasks": [{"group": "swarm"}]},
        result={"results": [{"status": "done", "summary": "fresh"}]},
        session_id="new-session",
        turn_id="turn-9",
    )
    assert load_swarm(tmp_path, old["id"])["workers"][0]["log"] == "old"
    current_plan = plan_from_decomposition("now", "general", {})
    current = new_swarm("general", "now", current_plan)
    current["status"] = "thinking"
    current["session_id"] = "new-session"
    save_swarm(tmp_path, current)
    plugin._load_swarm_plan().mark_swarm_turn(tmp_path, "new-session", "turn-9", current["id"])
    plugin._record_delegate(
        "delegate_task",
        args={"tasks": [{"group": "swarm"}]},
        result={"results": [{"status": "done", "summary": "fresh"}]},
        session_id="new-session",
        turn_id="turn-9",
    )
    updated = load_swarm(tmp_path, current["id"])
    assert updated["workers"][0]["output"] == "fresh"
    assert load_swarm(tmp_path, old["id"])["workers"][0]["log"] == "old"


def _swarm_plugin():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "plugins" / "swarm-bot" / "__init__.py"
    spec = importlib.util.spec_from_file_location("swarm_bot_turn_plugin", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_finish_workers_is_done_unless_every_worker_failed():
    from hermes_swarm.swarm import finish_workers

    record = {"status": "thinking", "verifier": {"status": "thinking", "output": ""}, "synthesis": {"status": "thinking", "output": ""}}
    assert finish_workers(record, [{"status": "done", "output": "notes"}, {"status": "error", "output": ""}]) == "done"
    assert record["status"] == "done"
    assert record["verifier"]["status"] == "skipped"
    assert record["synthesis"]["status"] == "skipped"
    written = {"status": "thinking", "verifier": {"status": "done", "output": "checked"}, "synthesis": {"status": "error", "output": ""}}
    assert finish_workers(written, [{"status": "done", "output": "notes"}]) == "done"
    assert written["verifier"]["status"] == "done"
    assert written["synthesis"]["status"] == "error"
    failed = {"status": "thinking", "verifier": {"status": "queued", "output": ""}, "synthesis": {"status": "thinking", "output": ""}}
    assert finish_workers(failed, [{"status": "error"}, {"status": "error"}]) == "error"
    assert failed["status"] == "error"
    assert failed["verifier"]["status"] == "skipped"


def test_delegate_error_is_not_treated_as_success():
    from hermes_swarm.swarm import apply_delegate_result, plan_from_decomposition

    plan = plan_from_decomposition("compare", "general", {})
    apply_delegate_result(plan, {"error": "delegate_task requires a parent agent context."})
    assert plan["status"] == "error"
    assert all(worker["status"] == "error" for worker in plan["workers"])
    assert "accepted" not in plan["workers"][0]["log"]
    assert "parent agent context" in plan["workers"][0]["log"]


def test_commented_gemini_key_is_not_usable(tmp_path: Path, monkeypatch):
    from hermes_swarm.council import connected_providers

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "present-but-not-printed")
    (tmp_path / ".env").write_text(
        "DEEPSEEK_API_KEY=from-file\n# GEMINI_API_KEY=commented\n# GOOGLE_API_KEY=commented\n",
        encoding="utf-8",
    )
    names = connected_providers(tmp_path)
    assert "deepseek" in names
    assert "gemini" not in names


def test_plain_swarm_is_a_normal_turn():
    from hermes_swarm.swarm import swarm_turn_text

    text = swarm_turn_text("compare the notes")
    assert "swarm-playbook" in text
    assert "delegate_task" in text
    assert "compare the notes" in text
    assert "captain-first-mate" not in text


def test_selection_accepts_agents_and_models_and_rejects_captain():
    from hermes_swarm.roster import SelectionError, parse_command, run_queued

    parsed = parse_command("/council @research @developer model:gemini-2.5-flash Which rollout is safer?", "council")
    assert parsed["prompt"] == "Which rollout is safer?"
    assert [item["id"] for item in parsed["picks"]] == ["research", "developer", "gemini-2.5-flash"]
    assert parsed["picks"][0]["kind"] == "agent"
    assert parsed["picks"][2]["kind"] == "model"
    try:
        parse_command("/swarm @captain-first-mate do it", "swarm")
    except SelectionError as exc:
        assert "captain-first-mate" in str(exc)
    else:
        raise AssertionError("captain should be rejected")
    current = {"n": 0, "max": 0}
    lock = __import__("threading").Lock()

    def agent_call(row):
        import time

        with lock:
            current["n"] += 1
            current["max"] = max(current["max"], current["n"])
        time.sleep(0.05)
        with lock:
            current["n"] -= 1
        return {"text": row["id"], "error": ""}

    rows = [{"kind": "agent", "id": name, "status": "queued", "log": "", "output": ""} for name in ("research", "developer", "media", "automation")]
    run_queued(rows, model_call=lambda row: {}, agent_call=agent_call, parallel=3, kanban_processes=2)
    assert current["max"] <= 2
    assert all(row["status"] == "done" for row in rows)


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
        {"agent": "research", "message": "/swarm @research compare the notes", "session": "panel:research"},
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
