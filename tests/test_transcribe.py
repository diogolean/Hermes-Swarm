"""Groq transcription stays behind panel auth and does not log audio or text."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.transcribe import TranscribeError, transcribe_audio


class _Response:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_transcribe_audio_sends_no_language_and_returns_text():
    seen = {}

    def opener(request, timeout=0):
        del timeout
        seen["auth"] = request.get_header("Authorization")
        seen["user_agent"] = request.get_header("User-agent")
        seen["accept"] = request.get_header("Accept")
        seen["body"] = request.data
        return _Response(b'{"text":"ola mundo"}')

    text = transcribe_audio(b"RIFFfake", "speech.webm", api_key="groq-test", opener=opener)
    assert text == "ola mundo"
    assert seen["auth"] == "Bearer groq-test"
    assert seen["user_agent"] == "hermes-swarm-bot/1.0 (+https://herdz.diogolean.com)"
    assert "Python-urllib" not in seen["user_agent"]
    assert seen["accept"] == "application/json"
    assert b'name="language"' not in seen["body"]
    assert b"whisper-large-v3-turbo" in seen["body"]
    assert b"RIFFfake" in seen["body"]


def test_transcribe_audio_rejects_empty_and_oversized_input():
    def opener(request, timeout=0):
        del request, timeout
        raise AssertionError("opener should not be called")

    try:
        transcribe_audio(b"", "speech.webm", api_key="groq-test", opener=opener)
        raise AssertionError("empty audio was accepted")
    except TranscribeError as exc:
        assert "empty" in str(exc)
    try:
        transcribe_audio(b"x", "speech.webm", api_key="", opener=opener)
        raise AssertionError("missing key was accepted")
    except TranscribeError as exc:
        assert "not configured" in str(exc)
    try:
        transcribe_audio(b"x" * (25 * 1024 * 1024 + 1), "speech.webm", api_key="groq-test", opener=opener)
        raise AssertionError("huge audio was accepted")
    except TranscribeError as exc:
        assert "too large" in str(exc)


def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def _audio_body() -> tuple[bytes, str]:
    boundary = "----herdztest"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="audio"; filename="speech.webm"\r\n'
        "Content-Type: audio/webm\r\n\r\n"
    ).encode() + b"fake-audio" + f"\r\n--{boundary}--\r\n".encode()
    return body, boundary


def test_transcribe_endpoint_uses_the_panel_session_and_does_not_log_text(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "groq-test")

    def opener(request, timeout=0):
        del timeout
        header = f"Content-Type: {request.get_header('Content-type')}\r\nMIME-Version: 1.0\r\n\r\n".encode()
        message = BytesParser(policy=default).parsebytes(header + request.data)
        names = []
        for part in message.iter_parts():
            names.append(part.get_param("name", header="content-disposition"))
        assert "language" not in names
        return _Response(b'{"text":"bom dia"}')

    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "",
        hermes_home=tmp_path / "home",
        urlopen=opener,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    body, boundary = _audio_body()
    anonymous = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcribe",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        urllib.request.urlopen(anonymous, timeout=5)
        raise AssertionError("anonymous transcribe was accepted")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    cookie = _login(port)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/transcribe",
        data=body,
        headers={"Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = json.loads(response.read().decode())
    assert payload == {"text": "bom dia"}
    captured = capsys.readouterr()
    assert "bom dia" not in captured.err
    assert "fake-audio" not in captured.err
    assert "groq-test" not in captured.err
    server.shutdown()
