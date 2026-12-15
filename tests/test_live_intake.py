"""Live intake: steer a running agent, and do not drop messages."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.gateway_runs import _remember_history
from hermes_swarm.stream_reply import interpret_event


def test_frontend_intake_keeps_order_and_queues_the_rest():
    script = r"""
const intake = require("./web/swarm-bot/intake.js");
const steer = intake.classifyIntake({ active: true, text: "check the inbox", files: [] });
if (steer.action !== "steer" || steer.tag !== "Added to current task") process.exit(1);
const refused = intake.noteSteerResult({ text: "later" }, { accepted: false, reason: "finished" });
if (!refused.continuation || refused.tag !== "Next turn") process.exit(2);
const pending = intake.continuationText(
  [{ text: "later", continuation: true }],
  ["later", "one more"],
);
if (pending !== "later\none more") process.exit(3);
const files = intake.classifyIntake({ active: true, text: "see this", files: [{ name: "a.png" }] });
if (files.action !== "queue" || files.tag !== "Next turn") process.exit(4);
const burst = intake.applyBurst(
  [{ text: "one" }, { text: "two" }, { text: "three" }],
  [{ accepted: true }, { accepted: false }, { accepted: true }],
);
const texts = burst.rows.map((row) => row.text).join(",");
if (texts !== "one,two,three") process.exit(5);
if (burst.rows[0].tag !== "Added to current task") process.exit(6);
if (burst.continuation !== "two") process.exit(7);
const shown = [{ role: "user", text: "one" }];
if (!intake.userAlreadyShown(shown, { role: "user", text: "one" })) process.exit(8);
if (intake.userAlreadyShown(shown, { role: "user", text: "two" })) process.exit(9);
"""
    completed = subprocess.run(
        ["node", "-e", script],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_history_does_not_replay_a_steered_line():
    history: list[dict[str, str]] = []
    _remember_history(history, "user", "open the inbox")
    _remember_history(history, "user", "open the inbox")
    _remember_history(history, "assistant", "Two unread.")
    _remember_history(history, "user", "and the second")
    assert [item["content"] for item in history] == ["open the inbox", "Two unread.", "and the second"]


def test_run_events_carry_steer_and_pending():
    steered = interpret_event({"event": "run.steered", "data": json.dumps({"input": "also this"})})
    assert steered == {"kind": "steered", "text": "also this"}
    done = interpret_event(
        {"event": "run.completed", "data": json.dumps({"output": "ok", "pending_steer": ["late one"]})}
    )
    assert done["pending_steer"] == ["late one"]


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_steer_proxy_maps_the_run_and_hides_the_key(tmp_path: Path, capsys):
    seen: list[tuple[str, bytes]] = []
    phrase = "panel-steer-marker"

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            seen.append((self.path, body))
            if self.path.endswith("/run_closed/steer"):
                payload = json.dumps({"error": {"code": "run_not_accepting_steer", "message": phrase}}).encode()
                self.send_response(409)
            elif self.path.endswith("/steer"):
                payload = json.dumps({"accepted": True}).encode()
                self.send_response(200)
            elif self.path.endswith("/stop"):
                payload = b"{}"
                self.send_response(200)
            else:
                payload = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        f"http://127.0.0.1:{gateway.server_address[1]}",
        phrase,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    cookie = _login(port)
    progress = "a" * 32
    server.herdz_runs = {
        "by_progress": {
            progress: {"agent": "general", "profile": "default", "run_id": "run_live_1", "pending_steer": []}
        },
        "by_agent": {"general": progress},
    }

    def post(path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Cookie": cookie, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode())

    accepted = post("/api/chat/steer", {"agent": "general", "progress": progress, "text": "fold this in"})
    assert accepted == {"accepted": True}
    assert seen[0][0] == "/v1/runs/run_live_1/steer"
    assert json.loads(seen[0][1]) == {"input": "fold this in"}
    missing = post("/api/chat/steer", {"agent": "general", "progress": "b" * 32, "text": "too late"})
    assert missing == {"accepted": False, "reason": "finished"}
    server.herdz_runs["by_progress"][progress]["run_id"] = "run_closed"
    refused = post("/api/chat/steer", {"agent": "general", "progress": progress, "text": "after the end"})
    assert refused == {"accepted": False, "reason": "finished"}
    assert any(path.endswith("/v1/runs/run_closed/steer") for path, _body in seen)
    stopped = post("/api/chat/cancel", {"id": progress, "agent": "general"})
    assert stopped["ok"] is True
    assert any(path == "/v1/runs/run_closed/stop" for path, _body in seen)
    logged = capsys.readouterr().err
    assert phrase not in logged
    assert phrase not in json.dumps(accepted)
    server.shutdown()
    gateway.shutdown()
