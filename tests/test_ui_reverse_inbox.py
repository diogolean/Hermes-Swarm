import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.ui_reverse import UiReverseError
from hermes_swarm.ui_reverse_inbox import parse_upload, pending_bundle, send_build


def test_pending_bundle_pairs_a_new_topic_message_with_a_cached_photo(tmp_path: Path):
    folder = tmp_path / "cache" / "images"
    folder.mkdir(parents=True)
    photo = folder / "tela.png"
    photo.write_bytes(b"png")
    connection = sqlite3.connect(tmp_path / "state.db")
    connection.execute("create table sessions (id text, thread_id text)")
    connection.execute("create table messages (id integer, session_id text, role text, content text, timestamp real)")
    connection.execute("insert into sessions values ('s', '24')")
    connection.execute("insert into messages values (7, 's', 'user', 'foto', ?)", (time.time(),))
    connection.commit()
    connection.close()
    files, newest = pending_bundle(tmp_path, {"message_ids": {}, "files": []}, thread_id="24", now=time.time())
    assert files == [photo]
    assert newest == 7


def test_send_build_hides_the_bot_token():
    build = Path("/tmp/build-note.md")
    build.write_text("# plano\n", encoding="utf-8")

    def opener(request, timeout=60):
        raise OSError("network failed for secret-token-value")

    with pytest.raises(UiReverseError) as caught:
        send_build("secret-token-value", "100", "24", build, "verificacao", opener=opener)
    assert "secret-token-value" not in str(caught.value)

    class Reply:
        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self) -> "Reply":
            return self

        def __exit__(self, *args) -> bool:
            return False

    send_build("secret-token-value", "100", "24", build, "verificacao", opener=lambda request, timeout=60: Reply())


def test_panel_upload_returns_build_for_the_selected_writer(tmp_path: Path):
    seen: dict[str, str] = {}

    def runner(source: Path, output: Path, model: str) -> dict:
        seen["model"] = model
        output.mkdir(parents=True, exist_ok=True)
        (output / "BUILD.md").write_text("# plano\n", encoding="utf-8")
        return {"screens": 1, "skipped": [], "reason_model": model, "vision_model": "gemini-2.5-flash-lite"}

    home = tmp_path / "home"
    home.mkdir()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    server.RequestHandlerClass.study_runner = staticmethod(runner)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    boundary = "----panel"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="tela.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode() + b"\x89PNG\r\n" + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ui-reverse?model=deepseek-v4-pro",
        data=body,
        method="POST",
        headers={"Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 202
    for _ in range(20):
        status_request = urllib.request.Request(f"http://127.0.0.1:{port}/api/ui-reverse", headers={"Cookie": cookie})
        with urllib.request.urlopen(status_request, timeout=5) as response:
            payload = json.loads(response.read().decode())
        if payload["state"] == "ready":
            break
        time.sleep(0.05)
    assert payload["state"] == "ready"
    assert seen["model"] == "deepseek-v4-pro"
    download = urllib.request.Request(f"http://127.0.0.1:{port}/api/ui-reverse/BUILD.md", headers={"Cookie": cookie})
    with urllib.request.urlopen(download, timeout=5) as response:
        assert response.read().decode().startswith("# plano")
    server.shutdown()
    parsed = parse_upload(f"multipart/form-data; boundary={boundary}", body)
    assert parsed[0][0] == "tela.png"
