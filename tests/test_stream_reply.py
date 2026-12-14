"""Gateway chat tokens stay visible without flashing DSML markup."""

from __future__ import annotations

import json

from hermes_swarm.bot_ui import completion_request, gateway_stream
from hermes_swarm.dsml import display_assistant_text
from hermes_swarm.stream_reply import DsmlStream, relay_chunks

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
    seen: list[tuple[str, str]] = []

    def opener(req, timeout=180):
        del req, timeout
        return _Stream(sse, "text/event-stream")

    text, failure, runtime = gateway_stream(request, opener, "gw-secret", lambda visible, tool: seen.append((visible, tool)))
    assert failure == ""
    assert text == "Hello there"
    assert runtime["model"] == "deepseek-v4-flash"
    assert any(tool == "gmail_search" for _visible, tool in seen)
    assert all("DSML" not in visible for visible, _tool in seen)
    assert "gw-secret" not in text

    body = json.dumps({"choices": [{"message": {"content": "plain answer"}}], "model": "deepseek-v4-flash"}).encode()

    def json_opener(req, timeout=180):
        del req, timeout
        return _Stream([body], "application/json")

    text, failure, runtime = gateway_stream(request, json_opener, "gw-secret", lambda visible, tool: seen.append((visible, tool)))
    assert failure == ""
    assert text == "plain answer"
    assert seen[-1][0] == "plain answer"
