import io
import json
import sqlite3
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermes_swarm.attachments import (
    AttachmentError,
    MAX_UPLOAD_FILE_BYTES,
    PANEL_UPLOAD_LIMIT,
    describe_image,
    model_sees_images,
    parse_chat_upload,
    prepare_context,
)
from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, consume_topic_attachments, make_server


def test_staged_prepared_attachments_use_native_vision_when_model_supports_it():
    """Panel chat sends staged ids with an empty ``files`` list; ``sees`` must still be true."""
    prepared = [("screen.png", b"\x89PNG", "/host/screen.png", "/opt/data/screen.png")]
    files: list[tuple[str, bytes]] = []
    provider = "openrouter"
    model = "openai/gpt-6.2-sol"
    has_files = bool(files or prepared)
    sees = has_files and model_sees_images(provider, model)
    assert sees

    def describe(*_args, **_kwargs):
        raise AssertionError("Gemini describe must not run when the chat model sees images")

    text, images, vision = prepare_context("analyze", files, sees=sees, describe=describe, prepared=prepared)
    assert len(images) == 1
    assert vision["read"] == 0
    assert "attached for the chat model" in text


def test_model_vision_follows_the_provider():
    assert model_sees_images("gemini", "gemini-3.5-flash-lite")
    assert model_sees_images("openai", "gpt-4o")
    assert model_sees_images("openrouter", "openai/gpt-6.2-sol")
    assert not model_sees_images("deepseek", "deepseek-v4-pro")
    assert not model_sees_images("openai", "gpt-3.5-turbo")


def test_upload_limit_allows_100_mb_files(monkeypatch: pytest.MonkeyPatch):
    assert MAX_UPLOAD_FILE_BYTES == 100 * 1024 * 1024
    assert PANEL_UPLOAD_LIMIT > MAX_UPLOAD_FILE_BYTES
    monkeypatch.setattr("hermes_swarm.attachments.CHAT_LIMIT", 100)
    with pytest.raises(AttachmentError, match="100 MB"):
        parse_chat_upload("multipart/form-data; boundary=x", b"x" * 200)


def test_parse_chat_upload_accepts_documents_and_other_files():
    boundary = "----files"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="message"\r\n\r\n'
        "olhe\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="nota.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
        "(Contrato)\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    fields, files = parse_chat_upload(f"multipart/form-data; boundary={boundary}", body)
    assert fields["message"] == "olhe"
    assert files[0][0] == "nota.pdf"
    other = body.replace(b"nota.pdf", b"run.exe")
    _fields, files = parse_chat_upload(f"multipart/form-data; boundary={boundary}", other)
    assert files[0][0] == "run.exe"


def test_text_model_receives_a_gemini_description_and_a_vision_model_receives_bytes():
    seen: list[str] = []

    def describe(name: str, data: bytes) -> str:
        seen.append(name)
        return "tela azul"

    text, images, vision = prepare_context("oi", [("tela.png", b"\x89PNG")], sees=False, describe=describe)
    assert "tela azul" in text
    assert "gemini-3.5-flash-lite" in text
    assert images == []
    assert seen == ["tela.png"]
    assert vision["seal"] == "lido por Gemini gemini-3.5-flash-lite"
    text, images, vision = prepare_context("oi", [("tela.png", b"\x89PNG")], sees=True, describe=describe)
    assert images[0][1] == "image/png"
    assert seen == ["tela.png"]
    assert vision["read"] == 0
    assert "attached for the chat model" in text
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("word/document.xml", "<w:t>Olá do doc</w:t>")
        zipped.writestr("leia.txt", "linha do zip")
    note, _images, _vision = prepare_context("", [("nota.docx", archive.getvalue()), ("pacote.zip", archive.getvalue())], sees=False, describe=describe)
    assert "Olá do doc" in note
    assert "linha do zip" in note


def test_zip_images_are_saved_and_described_before_the_text_model(tmp_path: Path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("msedge_01.png", b"\x89PNG-red")
        zipped.writestr("chrome_02.png", b"\x89PNG-blue")
        zipped.writestr("../escape.png", b"\x89PNG")
    calls: list[tuple[str, str]] = []

    def describe(name: str, data: bytes, model: str = "gemini-3.5-flash-lite") -> str:
        calls.append((Path(name).name, model))
        return "quadrado vermelho" if b"red" in data else "circulo azul"

    with pytest.raises(AttachmentError, match="escapes"):
        prepare_context("", [("shots.zip", archive.getvalue())], sees=False, describe=describe)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("msedge_01.png", b"\x89PNG-red")
        zipped.writestr("chrome_02.png", b"\x89PNG-blue")
    text, images, vision = prepare_context(
        "",
        [("shots.zip", archive.getvalue())],
        sees=True,
        describe=describe,
        home=tmp_path,
        session="panel:general",
    )
    assert calls == []
    assert len(images) == 2
    assert "attached for the chat model" in text
    assert len(list((tmp_path / "attachments").rglob("*.png"))) == 2
    assert vision["read"] == 0
    assert len(images) == 2


def test_a_failed_gemini_read_is_not_described_as_success():
    def describe(name: str, data: bytes, model: str = "") -> str:
        raise AttachmentError("Gemini HTTP 404 model missing")

    text, images, vision = prepare_context("", [("tela.png", b"\x89PNG")], sees=False, describe=describe)
    assert "A visão Gemini falhou" in text
    assert "não foi lido" in text
    assert "Gemini HTTP 404" in text
    assert vision["read"] == 0
    assert vision["seal"] == ""
    assert images == []


def test_describe_image_hides_the_key():
    def opener(request, timeout=60):
        raise OSError("network failed for vision-key-value")

    with pytest.raises(AttachmentError) as caught:
        describe_image("tela.png", b"\x89PNG", "vision-key-value", opener)
    assert "vision-key-value" not in str(caught.value)


def _login(port: int) -> str:
    import urllib.request

    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def test_panel_chat_puts_the_image_description_in_the_gateway_turn(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("hermes_swarm.model_catalog.read_provider_key", lambda _home, _provider: "")
    captured: dict[str, bytes] = {}

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            captured["body"] = self.rfile.read(length)
            payload = json.dumps({
                "model": "deepseek-chat",
                "runtime": {"provider": "deepseek", "model": "deepseek-chat", "route_source": "global"},
                "choices": [{"message": {"role": "assistant", "content": "vi a tela"}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        f"http://127.0.0.1:{gateway.server_address[1]}",
        "panel-gateway-key",
        hermes_home=home,
    )
    server.RequestHandlerClass.describe_image = staticmethod(lambda name, data: "tela azul")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    cookie = _login(port)
    boundary = "----chat"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="agent"\r\n\r\ngeneral\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="session"\r\n\r\npanel:general\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="message"\r\n\r\nolhe\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="tela.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode() + b"\x89PNG\r\n" + f"\r\n--{boundary}--\r\n".encode()
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=body,
        method="POST",
        headers={"Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = json.loads(response.read().decode())
    assert payload["reply"].startswith("vi a tela")
    assert "lido por Gemini gemini-3.5-flash-lite" in payload["reply"]
    assert "Model for this turn: deepseek deepseek-chat." in payload["reply"]
    sent = captured["body"].decode()
    assert "tela azul" in sent
    wire = json.loads(sent)
    assert wire["provider"] == "deepseek"
    assert wire["model"] == "deepseek-flash"
    last = wire["messages"][-1]["content"]
    assert isinstance(last, str)
    assert "tela azul" in last
    assert "image_url" not in sent
    assert "panel-gateway-key" not in sent
    server.shutdown()
    gateway.shutdown()


def _topic_db(home: Path, thread: str, row_id: int) -> None:
    connection = sqlite3.connect(home / "state.db")
    connection.execute("create table if not exists sessions (id text, thread_id text)")
    connection.execute("create table if not exists messages (id integer, session_id text, role text, content text, timestamp real)")
    connection.execute("insert into sessions values (?, ?)", (f"s-{thread}", thread))
    connection.execute("insert into messages values (?, ?, 'user', 'arquivo', ?)", (row_id, f"s-{thread}", time.time()))
    connection.commit()
    connection.close()


def test_a_file_on_a_topic_reaches_that_agent(tmp_path: Path):
    home = tmp_path / "home"
    (home / "cache" / "documents").mkdir(parents=True)
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    directory.agents["developer"].topic_id = "5"
    assert consume_topic_attachments(directory, home, describe=lambda name, data: "nao", deliver=lambda *args: None) == 0
    _topic_db(home, "5", 4)
    (home / "cache" / "documents" / "nota.pdf").write_bytes(b"(Contrato do agente)")
    got: list[tuple[str, str]] = []
    consume_topic_attachments(
        directory,
        home,
        describe=lambda name, data: "nao",
        deliver=lambda agent, text, images: got.append((agent.id, text)),
    )
    assert got and got[0][0] == "developer"
    assert "Contrato do agente" in got[0][1]


def test_ui_reverse_screenshots_stay_on_the_study(tmp_path: Path):
    home = tmp_path / "home"
    (home / "cache" / "images").mkdir(parents=True)
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    directory.agents["ui-reverse"] = Agent(id="ui-reverse", name="UI Reverse", description="", instructions="", topic_id="24")
    assert consume_topic_attachments(directory, home, describe=lambda name, data: "nao", deliver=lambda *args: None) == 0
    _topic_db(home, "24", 9)
    (home / "cache" / "images" / "tela.png").write_bytes(b"png")
    got: list[str] = []
    count = consume_topic_attachments(
        directory,
        home,
        describe=lambda name, data: "nao",
        deliver=lambda *args: got.append("called"),
    )
    assert count == 0
    assert got == []
