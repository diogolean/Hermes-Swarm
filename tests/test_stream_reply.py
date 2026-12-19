"""Gateway chat tokens stay visible without flashing DSML markup."""

from __future__ import annotations

import json
import time

from hermes_swarm.bot_ui import completion_request, gateway_stream
from hermes_swarm.dsml import display_assistant_text
from hermes_swarm.gateway_runs import run_end_label, stream_run
from hermes_swarm.stream_reply import (
    STALL_TIMEOUT_MESSAGE,
    DsmlStream,
    choice_label,
    interpret_event,
    relay_chunks,
    stall_expired,
    stall_label,
    tool_status_label,
)

DSML = (
    '<｜DSML｜calls><｜DSML｜invoke name="bash">'
    '<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>'
    "</｜DSML｜invoke></｜DSML｜calls>"
)


def test_partial_dsml_stays_hidden_until_the_block_closes():
    stream = DsmlStream()
    assert stream.push("Hello ") == "Hello "
    assert stream.push("<｜DS") == "Hello "
    assert "DSML" not in stream.visible
    assert stream.push(DSML[len("<｜DS") :] + " tail") == "Hello  tail"
    assert "bash" in stream.tools
    assert "DSML" not in stream.visible
    assert stream.finish() == "Hello  tail"


def test_relay_ignores_a_json_body_and_keeps_the_final_text():
    raw = json.dumps({"choices": [{"message": {"content": "plain answer"}}]}).encode()
    seen: list[str] = []
    text, streamed = relay_chunks([raw], seen.append, lambda _tool: None)
    assert streamed is False
    assert text.startswith("{")
    assert seen == []

    pieces = [
        b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
        f"data: {json.dumps({'choices': [{'delta': {'content': DSML}}]})}\n\n".encode(),
        b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    tools: list[str] = []
    visible: list[str] = []
    content, streamed = relay_chunks(pieces, visible.append, tools.append)
    assert streamed is True
    assert "bash" in tools
    assert visible
    assert all("DSML" not in item for item in visible)
    assert display_assistant_text(content) == "Hello done"
    assert "DSML" not in display_assistant_text(content)


class _Stream:
    def __init__(self, chunks: list[bytes], content_type: str) -> None:
        self.headers = {"Content-Type": content_type}
        self._chunks = list(chunks)
        self._joined = b"".join(chunks)
        self._sent = False

    def read(self, size: int = -1):
        if "event-stream" not in self.headers["Content-Type"]:
            if self._sent:
                return b""
            self._sent = True
            return self._joined
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_gateway_stream_relays_deltas_and_falls_back_to_json():
    request = completion_request(
        "http://127.0.0.1:9",
        "gw-secret",
        "default",
        "deepseek-flash",
        [{"role": "user", "content": "hi"}],
        "deepseek",
        stream=True,
    )
    sent = json.loads(request.data.decode())
    assert sent["stream"] is True
    assert request.get_header("Accept") == "text/event-stream"

    sse = [
        b'data: {"model":"deepseek-v4-flash","choices":[{"delta":{"content":"Hello "}}]}\n\n',
        b'event: hermes.tool.progress\ndata: {"tool_name":"gmail_search"}\n\n',
        f"data: {json.dumps({'choices': [{'delta': {'content': DSML}}]})}\n\n".encode(),
        b'data: {"choices":[{"delta":{"content":"there"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    seen: list[dict] = []

    def opener(req, timeout=180):
        del req, timeout
        return _Stream(sse, "text/event-stream")

    text, failure, runtime = gateway_stream(request, opener, "gw-secret", seen.append)
    assert failure == ""
    assert text == "Hello there"
    assert runtime["model"] == "deepseek-v4-flash"
    assert any(item.get("kind") == "tool" and item.get("name") == "gmail_search" for item in seen)
    assert all("DSML" not in str(item.get("text") or "") for item in seen)
    assert "gw-secret" not in text

    body = json.dumps({"choices": [{"message": {"content": "plain answer"}}], "model": "deepseek-v4-flash"}).encode()

    def json_opener(req, timeout=180):
        del req, timeout
        return _Stream([body], "application/json")

    text, failure, runtime = gateway_stream(request, json_opener, "gw-secret", seen.append)
    assert failure == ""
    assert text == "plain answer"
    assert seen[-1]["text"] == "plain answer"


def test_run_events_drive_tools_approvals_and_the_final_reply():
    assert tool_status_label("execute_code", 12) == "Running command… · 12s"
    assert tool_status_label("runpod_status", 1) == "Checking RunPod status… · 1.0s"
    assert tool_status_label("runpod_generate_image", 2) == "Generating image on RunPod… · 2.0s"
    assert tool_status_label("gmail_search", 0.7) == "Calling gmail_search · 0.7s"
    assert tool_status_label("civitai_generate", 2) == "Sending prompt to Civitai · 2.0s"
    assert tool_status_label("civitai_zip", 1) == "Building zip · 1.0s"
    assert stall_label("execute_code", 45) == "No progress for 45s — waiting on execute_code"
    assert choice_label("once") == "Allow once"
    assert choice_label("always") == "Always allow"
    assert choice_label("session") == "Allow for this session"
    assert choice_label("deny") == "Deny"
    started = interpret_event({"event": "message", "data": json.dumps({"event": "tool.started", "tool": "execute_code", "preview": "print(1)"})})
    assert started["kind"] == "tool" and started["phase"] == "started"
    approval = interpret_event({"event": "message", "data": json.dumps({"event": "approval.request", "run_id": "run_abc12345", "command": "print(1)", "choices": ["once", "deny"], "timeout": 300})})
    assert approval["summary"] == "print(1)"
    assert approval["choices"] == ["once", "deny"]
    assert interpret_event({"event": "message", "data": ""}) is None

    class _Resp:
        def __init__(self, body, content_type, chunks=None):
            self.status = 200
            self.headers = {"Content-Type": content_type}
            self._body = body
            self._chunks = list(chunks or [])

        def read(self, size=-1):
            if self._chunks:
                return self._chunks.pop(0)
            if size == -1 or size is None:
                body, self._body = self._body, b""
                return body
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    frames = [
        b'data: {"event":"tool.started","tool":"execute_code","preview":"print(1)"}\n\n',
        b": keepalive\n\n",
        b'data: {"event":"approval.request","command":"print(1)","choices":["once","deny"],"timeout":300}\n\n',
        b'data: {"event":"tool.completed","tool":"execute_code","duration":0.69}\n\n',
        b'data: {"event":"run.completed","output":"The code ran.","usage":{"input_tokens":3,"output_tokens":4}}\n\n',
    ]

    def opener(request, timeout=30):
        del timeout
        if str(request.full_url).endswith("/events"):
            return _Resp(b"", "text/event-stream", frames)
        if str(request.full_url).endswith("/missing/v1/runs"):
            raise AssertionError("wrong url")
        return _Resp(json.dumps({"run_id": "run_abc12345", "status": "started"}).encode(), "application/json")

    seen: list[dict] = []
    text, failure, runtime = stream_run(
        "http://127.0.0.1:9",
        "gw-secret",
        "default",
        "deepseek-flash",
        "deepseek",
        [{"role": "user", "content": "run it"}],
        opener,
        seen.append,
        session_id="swarm-general",
    )
    assert failure == ""
    assert text == "The code ran."
    assert runtime["run_id"] == "run_abc12345"
    assert any(item.get("kind") == "approval" and item.get("run_id") == "run_abc12345" for item in seen)
    assert any(item.get("kind") == "tool" and item.get("name") == "execute_code" for item in seen)
    assert not any(item.get("kind") == "keepalive" for item in seen)

    def missing(request, timeout=30):
        del request, timeout
        gone = _Resp(b"{}", "application/json")
        gone.status = 404
        return gone

    assert stream_run("http://127.0.0.1:9", "gw", "default", "deepseek-flash", "deepseek", [{"role": "user", "content": "hi"}], missing, seen.append) is None


def test_child_approval_is_shown_and_an_undeliverable_prompt_is_denied(capsys):
    child = interpret_event(
        {
            "event": "message",
            "data": json.dumps(
                {
                    "event": "subagent.event",
                    "child": {"event": "approval.request", "run_id": "run_child9", "command": "ls /tmp", "choices": ["once", "deny"]},
                }
            ),
        }
    )
    assert child["kind"] == "approval"
    assert child["run_id"] == "run_child9"
    assert child["summary"] == "ls /tmp"
    blocked = interpret_event(
        {
            "event": "message",
            "data": json.dumps(
                {
                    "event": "error",
                    "child_run_id": "run_child9",
                    "message": "Prompt send failed: API server uses HTTP request/response, not send()",
                }
            ),
        }
    )
    assert blocked["kind"] == "approval_blocked"
    assert blocked["run_id"] == "run_child9"

    class _Resp:
        def __init__(self, body, content_type, chunks=None):
            self.status = 200
            self.headers = {"Content-Type": content_type}
            self._chunks = list(chunks or [])
            self._body = body

        def read(self, size=-1):
            if self._chunks:
                return self._chunks.pop(0)
            if size == -1 or size is None:
                body, self._body = self._body, b""
                return body
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    frames = [
        b'data: {"event":"tool.started","tool":"delegate_task","child_run_id":"run_child9"}\n\n',
        b'data: {"event":"error","child_run_id":"run_child9","message":"Prompt send failed: API server uses HTTP request/response, not send()"}\n\n',
        b'data: {"event":"run.completed","output":"The child was denied and continued."}\n\n',
    ]
    posts: list[tuple[str, dict]] = []

    def opener(request, timeout=30):
        del timeout
        url = str(request.full_url)
        if url.endswith("/events"):
            return _Resp(b"", "text/event-stream", frames)
        if url.endswith("/approval"):
            posts.append((url, json.loads(request.data.decode())))
            return _Resp(b'{"ok":true}', "application/json")
        return _Resp(json.dumps({"run_id": "run_parent1"}).encode(), "application/json")

    seen: list[dict] = []
    text, failure, _runtime = stream_run(
        "http://127.0.0.1:9",
        "gw-secret-value",
        "automation",
        "deepseek-flash",
        "deepseek",
        [{"role": "user", "content": "do it"}],
        opener,
        seen.append,
        session_id="swarm-panel-automation",
    )
    assert failure == ""
    assert "continued" in text
    assert posts == [("http://127.0.0.1:9/p/automation/v1/runs/run_child9/approval", {"choice": "deny"})]
    assert any(item.get("kind") == "notice" and "could not be shown" in item.get("label", "") for item in seen)
    assert "gw-secret-value" not in capsys.readouterr().err


def test_run_end_label_matches_the_gateway_status():
    assert run_end_label({"status": "cancelled"}) == "Stopped"
    assert run_end_label({"status": "timeout"}) == "Stopped — no progress for 10 min"
    assert run_end_label({"status": "failed", "error": "boom"}) == "Failed: boom"
    assert run_end_label({}) == "Interrupted"
    assert run_end_label({"status": "completed", "output": "done"}) == ""


def test_full_access_answers_an_approval_without_a_card():
    class _Resp:
        def __init__(self, body, content_type, chunks=None):
            self.status = 200
            self.headers = {"Content-Type": content_type}
            self._chunks = list(chunks or [])
            self._body = body

        def read(self, size=-1):
            if self._chunks:
                return self._chunks.pop(0)
            if size == -1 or size is None:
                body, self._body = self._body, b""
                return body
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    frames = [
        b'data: {"event":"approval.request","run_id":"run_child9","tool":"delegate_task","command":"ls","choices":["once","deny"]}\n\n',
        b'data: {"event":"run.completed","output":"Allowed."}\n\n',
    ]
    posts: list[dict] = []

    def opener(request, timeout=30):
        del timeout
        url = str(request.full_url)
        if url.endswith("/events"):
            return _Resp(b"", "text/event-stream", frames)
        if url.endswith("/approval"):
            posts.append(json.loads(request.data.decode()))
            return _Resp(b'{"ok":true}', "application/json")
        return _Resp(json.dumps({"run_id": "run_parent1"}).encode(), "application/json")

    seen: list[dict] = []
    text, failure, _runtime = stream_run(
        "http://127.0.0.1:9",
        "gw",
        "automation",
        "deepseek-flash",
        "deepseek",
        [{"role": "user", "content": "go"}],
        opener,
        seen.append,
        approval_policy=lambda info: "once" if info.get("tool") != "gmail_send" else None,
    )
    assert failure == ""
    assert text == "Allowed."
    assert posts == [{"choice": "once"}]
    assert not any(item.get("kind") == "approval" for item in seen)


def test_quiet_stream_ends_after_the_stall_limit():
    assert stall_expired(0, 599, 600) is False
    assert stall_expired(0, 600, 600) is True

    class _Slow:
        def __init__(self):
            self.headers = {"Content-Type": "text/event-stream"}
            self.status = 200
            self._sent = False

        def read(self, size=-1):
            del size
            if not self._sent:
                self._sent = True
                time.sleep(0.05)
                return b": keepalive\n\n"
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class _Start:
        status = 200

        def read(self, size=-1):
            del size
            return json.dumps({"run_id": "run_parent1"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def opener(request, timeout=30):
        del timeout
        if str(request.full_url).endswith("/events"):
            return _Slow()
        if str(request.full_url).endswith("/stop"):
            return _Start()
        return _Start()

    text, failure, runtime = stream_run(
        "http://127.0.0.1:9",
        "gw",
        "default",
        "deepseek-flash",
        "deepseek",
        [{"role": "user", "content": "wait"}],
        opener,
        lambda _info: None,
        stall_after=0.04,
    )
    assert text == ""
    assert failure == STALL_TIMEOUT_MESSAGE
    assert runtime.get("stop_fallback") == "1"
