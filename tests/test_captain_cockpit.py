"""Captain pause/resume/status, cockpit shell, and English control labels."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.captain import captain_status, start_captain, stop_captain
from hermes_swarm.captain_cockpit import compact, list_skills, load_state, orchestration, pause, resume, status

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")
SCRIPT = (ROOT / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
STYLE = (ROOT / "web" / "swarm-bot" / "app.css").read_text(encoding="utf-8")


class Done:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _runner(state):
    def run(argv, input=None, capture_output=True, text=True, timeout=20, check=False):
        del capture_output, text, timeout, check
        state.append(list(argv))
        if argv[:2] == ["docker", "inspect"]:
            return Done("true\n" if state.online else "false\n", returncode=0 if state.online else 1)
        if "tmux" in argv and "ls" in argv:
            lines = []
            for name in sorted(state.sessions):
                lines.append(name if name.startswith(("lane-", "captain-", "global-", "agent-")) else f"lane-{name}")
            return Done("".join(f"{line}\n" for line in lines))
        if "tmux" in argv and "new-session" in argv:
            state.sessions.add(argv[argv.index("-s") + 1])
            return Done()
        if "tmux" in argv and "capture-pane" in argv:
            return Done("ready\n")
        if "tmux" in argv and "kill-session" in argv:
            session = argv[argv.index("-t") + 1]
            state.sessions.discard(session)
            return Done()
        return Done(input or "")

    return run


class State(list):
    def __init__(self):
        super().__init__()
        self.online = True
        self.sessions = set()


def test_pause_resume_persist_lanes_flag(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "none"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    paused = pause(home)
    assert paused["lanes_paused"] is True
    assert paused["status"] == "paused"
    assert load_state(home)["lanes_paused"] is True
    resumed = resume(home)
    assert resumed["lanes_paused"] is False
    routing = resumed["routing"]
    assert routing["order"][0] == "deepseek/deepseek-v4-flash"
    assert "openrouter/deepseek/deepseek-chat-v3-0324" in routing["failover"]
    assert "recovery_probe" in routing


def test_live_captain_stop_still_works(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path))
    state = State()
    runner = _runner(state)
    started = start_captain(runner=runner)
    assert started["captain_running"] is True
    stopped = stop_captain(runner=runner)
    assert stopped["captain_running"] is False
    live = captain_status(runner=runner)
    assert live["container_running"] is True


def test_compact_writes_handoff(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    payload = compact(home, reason="context high")
    assert payload["ok"] is True
    assert "handoff" in payload
    assert (home / "swarm-bot" / "captain-handoff.md").is_file()


def test_status_lists_sandbox_skills(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    skill = home / "swarm-bot" / "captain-sandbox" / ".agents" / "skills" / "lane-watch"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Lane watch\n", encoding="utf-8")
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    payload = status(home)
    ids = [row["id"] for row in payload["skills"]["skills"]]
    assert "lane-watch" in ids
    assert payload["costs"]["today"] >= 0
    listed = list_skills(home)
    assert listed["count"] >= 1


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_captain_pause_resume_status_api(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "missing-root"))
    state = State()
    monkeypatch.setattr("hermes_swarm.captain.subprocess.run", _runner(state))
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    cookie = _login(port)

    def call(path: str, payload: dict | None = None, method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        req.add_header("Cookie", cookie)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    code, body = call("/api/captain/status")
    assert code == 200
    assert body["container_running"] is True
    assert "routing" in body
    assert body["routing"]["primary"] == "deepseek/deepseek-v4-flash"
    code, body = call("/api/captain/pause", {}, method="POST")
    assert code == 200
    assert body["lanes_paused"] is True
    code, body = call("/api/captain/status")
    assert body["lanes_paused"] is True
    code, body = call("/api/captain/resume", {}, method="POST")
    assert code == 200
    assert body["lanes_paused"] is False
    code, body = call("/api/captain/queue")
    assert code == 200
    code, body = call("/api/captain/skills")
    assert code == 200
    code, body = call("/api/captain/orchestration")
    assert code == 200
    assert "active_processes" in body
    assert "workspaces" in body
    assert "recent_runs" in body
    assert "tmux_sessions" in body
    assert "action_needed" in body
    code, body = call("/api/captain/sync", {}, method="POST")
    assert code == 200
    code, body = call("/api/captain/compact", {"reason": "manual"}, method="POST")
    assert code == 200
    code, body = call("/api/captain/stop", {}, method="POST")
    assert code == 200
    assert body["captain_running"] is False
    server.shutdown()


def test_orchestration_reads_workspaces_and_never_raises(tmp_path: Path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    work = tmp_path / "workspaces" / "star-game"
    work.mkdir(parents=True)
    (work / "index.html").write_text("<html><body>game</body></html>\n", encoding="utf-8")
    (work / "game.js").write_text("console.log('play')\n", encoding="utf-8")
    ledger = home / "swarm-bot"
    ledger.mkdir()
    (ledger / "captain-spend.jsonl").write_text(
        json.dumps({"ts": "2026-12-25T03:00:00Z", "agent": "captain", "model": "deepseek/deepseek-v4-flash", "kind": "lane", "cost_usd": 0.12, "status": "ok"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("HERDZ_CAPTAIN_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    payload = orchestration(home)
    names = [row["name"] for row in payload["workspaces"]]
    assert "star-game" in names
    game = next(row for row in payload["workspaces"] if row["name"] == "star-game")
    assert game["has_preview"] is True
    assert game["preview_url"] == "/api/captain/preview/star-game/"
    assert any(item["path"] == "game.js" or item["path"] == "index.html" for item in game["recent_files"])
    assert payload["recent_runs"]
    assert payload["recent_runs"][0]["cost_usd"] == 0.12
    assert payload["action_needed"] == []
    (ledger / "captain-spend.jsonl").write_text(
        json.dumps({"ts": "2026-12-25T03:01:00Z", "agent": "captain", "model": "deepseek/deepseek-v4-flash", "kind": "lane", "cost_usd": 0.4, "status": "failed"}) + "\n",
        encoding="utf-8",
    )
    failed = orchestration(home)
    assert failed["action_needed"]
    assert any(row["kind"] == "failed-run" for row in failed["action_needed"])
    missing = orchestration(tmp_path / "missing-home")
    assert missing["workspaces"] == [] or isinstance(missing["workspaces"], list)
    assert isinstance(missing["active_processes"], list)
    assert isinstance(missing["tmux_sessions"], list)
    assert isinstance(missing["action_needed"], list)


def test_cockpit_shell_is_english_and_keeps_gpu_labels():
    for needle in (
        'id="captain-cockpit"',
        "CONTROL",
        "Pause",
        "Resume",
        "Stop",
        "Refresh",
        "Sync",
        "Compact",
        "Spaces &amp; Lanes",
        "Cockpit",
        "Queue",
        "Skills",
        "Memories",
        "Orchestration",
        "RESULTS",
        "Costs",
        "Focus",
        "Inspector",
        'id="captain-topbar"',
        'id="captain-start"',
        "Export CSV",
        "CLOUD GPU OFF",
        "Today",
        "From",
        "To",
    ):
        assert needle in PAGE
    assert "CLOUD GPU ON" in SCRIPT
    assert "CLOUD GPU OFF" in SCRIPT
    assert "CLOUD GPU ON" not in STYLE
    assert 'id="costs-from"' in PAGE
    assert 'id="costs-to"' in PAGE
    assert "function openCaptainCockpit(" in SCRIPT
    assert "/api/costs/summary" in SCRIPT
    assert "/api/captain/pause" in SCRIPT
    assert "/api/captain/global-terminal" in SCRIPT
    assert "/api/captain/global-terminal/keys" in SCRIPT
    assert "Start Captain" in SCRIPT
    assert "function scheduleCockpitFit(" in SCRIPT
    assert 'type: "redraw"' in SCRIPT
    assert "captain-fullscreen" in SCRIPT
    assert "setCaptainInspector(" in SCRIPT
    assert ".cockpit-bar" not in SCRIPT
    assert "grid-template-columns: 190px" in STYLE
    assert "/api/captain/orchestration" in SCRIPT
    assert "Standing by — idle" in SCRIPT
    assert "No action needed" in SCRIPT
    assert "Needs You" in SCRIPT
    assert "In Progress" in SCRIPT
    assert "Previews &amp; History" in SCRIPT
    assert "ACTION" in SCRIPT
    assert "RUNNING" in SCRIPT
    assert 'missionPill("go")' in SCRIPT
    assert "body.captain-fullscreen .sidebar" in STYLE
