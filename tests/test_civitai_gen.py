"""Civitai generation uses a mocked orchestration API."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest

from hermes_swarm.civitai_gen import (
    GRETA_LORA_AIR,
    CivitaiError,
    generate,
    public_error,
    resolve_image,
    text_to_image_request,
)
from hermes_swarm.profile_provider import copy_profile_env_key, sync_profile_env_keys


class _Body:
    def __init__(self, payload, status=200):
        self._payload = payload if isinstance(payload, bytes) else payload.encode()
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _scripted(responses):
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request)
        url = request.full_url
        if request.get_method() == "PUT":
            return _Body(responses.get("cancel") or "{}")
        if "workflows?" in url:
            return _Body(responses["submit"])
        if "/job-1" in url:
            return _Body(responses["poll"])
        if url.startswith("https://images.example/"):
            return _Body(b"\xff\xd8\xff" + b"jpeg")
        raise AssertionError(url)

    opener.calls = calls
    return opener


def test_request_body_is_zimage_and_clamps_quantity():
    url, body = text_to_image_request(prompt="standing by a window in afternoon light", negative_prompt="blur", quantity=9, seed=7)
    assert url == "https://orchestration.civitai.com/v2/consumer/workflows?wait=120"
    assert body["allowMatureContent"] is False
    step = body["steps"][0]
    assert step["$type"] == "imageGen"
    payload = step["input"]
    assert payload["engine"] == "sdcpp"
    assert payload["ecosystem"] == "zImage"
    assert payload["model"] == "turbo"
    assert payload["operation"] == "createImage"
    assert payload["width"] == 832
    assert payload["height"] == 1216
    assert payload["cfgScale"] == 1
    assert payload["steps"] == 10
    assert payload["quantity"] == 4
    assert payload["negativePrompt"] == "blur"
    assert payload["seed"] == 7
    assert payload["loras"] == {GRETA_LORA_AIR: 1.0}
    assert payload["prompt"].startswith("Nerd Greta, This is a photograph of a young adult woman")
    assert "curvy figure with a large bust" in payload["prompt"]
    assert payload["prompt"].endswith("standing by a window in afternoon light")
    kept = text_to_image_request(
        prompt="Nerd Greta, This is a photograph of a young adult woman with fair skin and freckles, short hair, no glasses, slim figure, on a roof",
    )[1]["steps"][0]["input"]["prompt"]
    assert kept.startswith("Nerd Greta, This is a photograph of a young adult woman with fair skin")
    assert "slim figure" in kept
    assert kept.count("This is a photograph") == 1
    assert "urn:air:flux" not in json.dumps(body)
    turbo_url, turbo = text_to_image_request(prompt="Nerd Greta on a platform", model="turbo", quantity=0, lora="")
    assert "whatif" not in turbo_url
    turbo_input = turbo["steps"][0]["input"]
    assert turbo_input["model"] == "turbo"
    assert turbo_input["cfgScale"] == 1
    assert turbo_input["steps"] == 10
    assert turbo_input["quantity"] == 1
    assert "loras" not in turbo_input
    assert turbo_input["prompt"] == "Nerd Greta on a platform"
    mature_url, mature = text_to_image_request(prompt="portrait", allow_mature=True, preview=True)
    assert mature_url.endswith("?wait=120&whatif=true")
    assert mature["allowMatureContent"] is True
    flux_url, flux = text_to_image_request(prompt="portrait", model="urn:air:flux1:checkpoint:civitai:1@2", lora=GRETA_LORA_AIR, lora_strength=0.7)
    assert flux_url.startswith("https://orchestration.civitai.com/v2/consumer/workflows?wait=120")
    assert flux["steps"][0]["$type"] == "textToImage"
    assert flux["steps"][0]["input"]["additionalNetworks"][GRETA_LORA_AIR]["strength"] == 0.7
    assert flux["steps"][0]["input"]["model"].startswith("urn:air:flux1:")
    base = text_to_image_request(prompt="portrait", model="base")[1]["steps"][0]["input"]
    assert base["model"] == "base"
    assert base["cfgScale"] == 4
    assert base["steps"] == 25


def test_generate_downloads_and_logs_buzz(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    opener = _scripted(
        {
            "submit": json.dumps({"id": "job-1", "status": "processing"}),
            "poll": json.dumps(
                {
                    "status": "succeeded",
                    "buzz": 12,
                    "steps": [{"output": {"images": [{"url": "https://images.example/a.jpg"}]}}],
                }
            ),
        }
    )
    result = generate(tmp_path, "Greta by a window", opener=opener, today="2026-12-16", timeout=5, interval=0)
    assert result["paths"]
    saved = Path(result["paths"][0])
    assert saved.parent == tmp_path / "media" / "civitai" / "2026-12-16"
    assert saved.suffix == ".jpg"
    assert saved.read_bytes().startswith(b"\xff\xd8")
    assert (tmp_path / "attachments" / "generated-civitai-expert" / "2026-12-16" / saved.name).is_file()
    assert "[[herdz-image:civitai/2026-12-16/" in result["text"]
    assert "/opt/data/" not in result["text"]
    assert "1 image." in result["text"]
    assert "Buzz cost: 12" in result["text"]
    logged = capsys.readouterr().err
    assert "civitai buzz cost=12" in logged
    assert "cv-key-1" not in logged
    posted = json.loads(opener.calls[0].data.decode())
    assert posted["steps"][0]["input"]["loras"][GRETA_LORA_AIR] == 1.0
    assert opener.calls[1].full_url.endswith("/job-1?wait=60")
    assert "cv-key-1" not in opener.calls[0].data.decode()


def test_insufficient_buzz_and_moderation_are_clear(monkeypatch):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")

    def buzz(request, timeout=30):
        del request, timeout
        raise HTTPError("https://orchestration.civitai.com", 402, "no", None, BytesIO(b'{"error":"insufficient buzz"}'))

    with pytest.raises(CivitaiError, match="not enough Buzz"):
        generate(Path("/tmp"), "x", opener=buzz)

    def blocked(request, timeout=30):
        del request, timeout
        raise HTTPError("https://orchestration.civitai.com", 400, "no", None, BytesIO(b'{"error":"moderation blocked"}'))

    with pytest.raises(CivitaiError, match="moderation"):
        generate(Path("/tmp"), "x", opener=blocked)
    assert "cv-key-1" not in public_error(402, "insufficient buzz cv-key-1")


def test_poll_timeout_cancels_the_workflow(monkeypatch):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request)
        if request.get_method() == "PUT":
            return _Body("{}")
        if "workflows?" in request.full_url:
            return _Body(json.dumps({"id": "job-1", "status": "processing"}))
        return _Body(json.dumps({"id": "job-1", "status": "scheduled"}))

    with pytest.raises(CivitaiError, match="timed out"):
        generate(Path("/tmp"), "a portrait", opener=opener, timeout=0, interval=0, sleeper=lambda _seconds: None)
    cancel = calls[-1]
    assert cancel.get_method() == "PUT"
    assert cancel.full_url.endswith("/workflows/job-1")
    assert json.loads(cancel.data.decode()) == {"status": "canceled"}


def test_preview_returns_buzz_without_downloading(tmp_path, monkeypatch):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request)
        return _Body(json.dumps({"cost": 9, "status": "succeeded"}))

    result = generate(tmp_path, "a portrait", opener=opener, preview=True)
    assert result["preview"] is True
    assert result["paths"] == []
    assert result["buzz"] == "9"
    assert "Buzz estimate: 9" in result["text"]
    assert "whatif=true" in calls[0].full_url
    assert not (tmp_path / "media").exists()


def test_withheld_output_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")

    def opener(request, timeout=30):
        del timeout
        if "workflows?" in request.full_url:
            return _Body(json.dumps({"id": "job-1", "status": "processing"}))
        return _Body(json.dumps({"status": "succeeded", "steps": [{"output": {"images": [{"available": False, "reason": "withheld"}]}}]}))

    with pytest.raises(CivitaiError, match="withheld"):
        generate(Path("/tmp"), "a portrait", opener=opener, timeout=5, interval=0)


def test_resolve_image_stays_in_the_civitai_folder(tmp_path):
    folder = tmp_path / "media" / "civitai" / "2026-12-16"
    folder.mkdir(parents=True)
    image = folder / "abc.png"
    image.write_bytes(b"png")
    assert resolve_image(tmp_path, "2026-12-16/abc.png") == image.resolve()
    with pytest.raises(CivitaiError):
        resolve_image(tmp_path, "../secrets/hermes.env")
    with pytest.raises(CivitaiError):
        resolve_image(tmp_path, "2026-12-16/missing.png")


def test_profile_sync_copies_the_civitai_key_and_skips_captain(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_swarm.profile_provider.os.chown", lambda *_args: None)
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    profile = tmp_path / "profiles" / "civitai-expert"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    captain = tmp_path / "profiles" / "captain-first-mate"
    captain.mkdir()
    (captain / "config.yaml").write_text("name: captain\n", encoding="utf-8")
    (captain / ".env").write_text("UNTOUCHED=1\n", encoding="utf-8")
    stamp = (captain / ".env").stat().st_mtime_ns
    names = sync_profile_env_keys(tmp_path)
    assert names == ["civitai-expert"]
    text = (profile / ".env").read_text(encoding="utf-8")
    assert "CIVITAI_API_KEY=cv-key-1" in text
    assert "cv-key-1" not in (profile / "config.yaml").read_text(encoding="utf-8")
    assert (captain / ".env").read_text(encoding="utf-8") == "UNTOUCHED=1\n"
    assert (captain / ".env").stat().st_mtime_ns == stamp
    (profile / ".env").write_text("CIVITAI_API_KEY=kept-key\n", encoding="utf-8")
    copy_profile_env_key(tmp_path, "civitai-expert", "CIVITAI_API_KEY", "cv-key-1")
    assert (profile / ".env").read_text(encoding="utf-8") == "CIVITAI_API_KEY=kept-key\n"


def test_civitai_expert_is_not_a_captain_profile():
    root = Path(__file__).resolve().parents[1] / "profiles" / "civitai-expert"
    soul = (root / "SOUL.md").read_text(encoding="utf-8")
    config = (root / "config.yaml").read_text(encoding="utf-8")
    plugin = (Path(__file__).resolve().parents[1] / "plugins" / "swarm-bot" / "__init__.py").read_text(encoding="utf-8")
    assert "deepseek-flash" in soul
    assert "Z-Image" in soul
    assert "Nerd Greta" in soul
    assert GRETA_LORA_AIR in soul
    assert "flux1" not in soul
    assert "allow_mature" in plugin
    assert "preview" in plugin
    assert "civitai_batch" in plugin
    assert "civitai_zip" in plugin
    assert "messy bun" in soul
    assert "young adult woman" in soul
    assert "curvy figure with a large bust, slim waist and wide hips with a full round butt" in soul
    assert "full length photo, head to toe, feet visible" in soul
    skill = (root / "skills" / "civitai-photo" / "SKILL.md").read_text(encoding="utf-8")
    source = (Path(__file__).resolve().parents[1] / "src" / "hermes_swarm" / "civitai_gen.py").read_text(encoding="utf-8")
    script = (Path(__file__).resolve().parents[1] / "scripts" / "herdz-civitai-batch.py").read_text(encoding="utf-8")
    assert "curvy figure with a large bust" in skill
    assert "full length photo, head to toe, feet visible" in skill
    assert "curvy figure with a large bust" in source
    assert "FULL_BODY_FRAMING" in source
    assert "curvy figure with a large bust" in script
    assert "full length photo, head to toe, feet visible" in script
    assert "BATCH_PROMPT_GUIDE" in plugin
    assert "Z-Image Turbo" in soul
    assert "captain" not in config
    assert "civitai" in config
    assert 'toolset="civitai"' in plugin
    assert 'name="civitai_generate"' in plugin
    timer = (Path(__file__).resolve().parents[1] / "src" / "hermes_swarm" / "bot_ui.py").read_text(encoding="utf-8")
    body = timer.split("def _phase_timer", 1)[1].split("\n    def ", 1)[0]
    assert '"thinking": "analyzing"' not in body


def test_batch_posts_each_image_into_chat_history(tmp_path, monkeypatch):
    import sqlite3

    from hermes_swarm.civitai_gen import run_batch
    from hermes_swarm.media_library import publish_chat, read_live

    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")

    def opener(request, timeout=30):
        del timeout
        if request.full_url.startswith("https://images.example/"):
            return _Body(b"\xff\xd8\xffok")
        return _Body(
            json.dumps(
                {
                    "status": "succeeded",
                    "cost": {"total": 10},
                    "steps": [{"output": {"images": [{"url": "https://images.example/a.jpg"}]}}],
                }
            )
        )

    result = run_batch(tmp_path, ["one", "two"], opener=opener, buzz_cap=30, pause=0, sleeper=lambda _seconds: None)
    database = tmp_path / "profiles" / "civitai-expert" / "state.db"
    rows = sqlite3.connect(database).execute("select content from messages where role = 'assistant' order by id").fetchall()
    texts = [row[0] for row in rows]
    assert sum("[[herdz-image:" in text for text in texts) == 2
    assert any("1/2 · 10 Buzz" in text for text in texts)
    assert any("[[herdz-zip:" in text and "2 of 2" in text for text in texts)
    assert result["status"] == "done"
    cursor, events = read_live(tmp_path, "civitai-expert", 0)
    assert any(event["kind"] == "image" and event["persisted"] for event in events)
    assert any(event["kind"] == "batch" for event in events)
    latest, empty = read_live(tmp_path, "civitai-expert", 0, backlog=False)
    assert empty == []
    assert latest == cursor
    again = publish_chat(
        tmp_path,
        "civitai-expert",
        texts[0],
        kind="image",
        key=f"batch:{result['id']}:{result['files'][0]}",
    )
    count = sqlite3.connect(database).execute("select count(*) from messages").fetchone()[0]
    assert count == 3
    assert again["message_id"]
    assert publish_chat(tmp_path, "captain-first-mate", "no", kind="image", key="secret") == {}
    assert not (tmp_path / "profiles" / "captain-first-mate").exists()


def test_media_live_poll_requires_a_session(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    from hermes_swarm.bot_ui import AgentDirectory, make_server
    from hermes_swarm.media_library import publish_chat

    publish_chat(tmp_path, "civitai-expert", "[[herdz-image:civitai/2026-12-16/a.jpg]]\n1/1 · 10 Buzz", kind="image", key="batch:abc12345:a")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/media/live?agent=civitai-expert&poll=1", timeout=5)
        assert denied.value.code == 401
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        poll = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/media/live?agent=civitai-expert&poll=1&since=1",
            headers={"Cookie": cookie},
        )
        with urllib.request.urlopen(poll, timeout=5) as response:
            payload = json.loads(response.read().decode())
        assert any("[[herdz-image:" in event["text"] for event in payload["events"])
    finally:
        server.shutdown()


def test_cost_total_wins_over_other_buzz_fields():
    from hermes_swarm.civitai_gen import buzz_cost

    assert buzz_cost({"buzz": 1, "cost": {"total": 10, "currency": "buzz"}}) == "10"


def test_batch_stops_at_the_buzz_cap(tmp_path, monkeypatch):
    from hermes_swarm.civitai_gen import run_batch

    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    calls = {"n": 0}

    def opener(request, timeout=30):
        del timeout
        if request.full_url.startswith("https://images.example/"):
            return _Body(b"\xff\xd8\xffok")
        calls["n"] += 1
        return _Body(
            json.dumps(
                {
                    "status": "succeeded",
                    "cost": {"total": 10},
                    "steps": [{"output": {"images": [{"url": "https://images.example/a.jpg"}]}}],
                }
            )
        )

    result = run_batch(tmp_path, ["one", "two", "three"], opener=opener, buzz_cap=10, pause=0, sleeper=lambda _seconds: None)
    assert result["status"] == "capped"
    assert result["done"] == 1
    assert calls["n"] == 1
    assert "herdz-zip:" in result["text"]


def test_batch_retries_a_transient_failure(tmp_path, monkeypatch):
    from hermes_swarm.civitai_gen import run_batch

    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    calls = {"n": 0}

    def opener(request, timeout=30):
        del timeout
        if request.full_url.startswith("https://images.example/"):
            return _Body(b"\xff\xd8\xffok")
        calls["n"] += 1
        if calls["n"] == 1:
            raise HTTPError("https://orchestration.civitai.com", 500, "no", None, BytesIO(b"temporary"))
        return _Body(
            json.dumps(
                {
                    "status": "succeeded",
                    "cost": {"total": 4},
                    "steps": [{"output": {"images": [{"url": "https://images.example/a.jpg"}]}}],
                }
            )
        )

    result = run_batch(tmp_path, ["one"], opener=opener, buzz_cap=20, retries=1, pause=0, sleeper=lambda _seconds: None)
    assert result["status"] == "done"
    assert result["done"] == 1
    assert calls["n"] == 2


def test_zip_stays_inside_media_and_filters_the_batch(tmp_path):
    import io
    import zipfile

    from hermes_swarm.media_library import MediaError, remember_image, resolve_media, zip_images

    day = tmp_path / "media" / "civitai" / "2026-12-16"
    day.mkdir(parents=True)
    (day / "a.jpg").write_bytes(b"\xff\xd8one")
    (day / "b.jpg").write_bytes(b"\xff\xd8two")
    remember_image(tmp_path, "civitai/2026-12-16/a.jpg", agent="civitai-expert", batch="abc12345")
    remember_image(tmp_path, "civitai/2026-12-16/b.jpg", agent="civitai-expert", batch="1234abcd")
    payload, filename = zip_images(tmp_path, batch="abc12345")
    assert filename == "herdz-abc12345.zip"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert archive.namelist() == ["civitai/2026-12-16/a.jpg"]
    selected, name = zip_images(tmp_path, files=["civitai/2026-12-16/a.jpg", "civitai/2026-12-16/b.jpg"])
    assert name == "herdz-selection.zip"
    with zipfile.ZipFile(io.BytesIO(selected)) as archive:
        assert archive.namelist() == ["civitai/2026-12-16/a.jpg", "civitai/2026-12-16/b.jpg"]
    with pytest.raises(MediaError):
        resolve_media(tmp_path, "../secrets/hermes.env")
    with pytest.raises(MediaError):
        zip_images(tmp_path, files=["../secrets/hermes.env"])


def test_media_zip_requires_a_session(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    from hermes_swarm.bot_ui import AgentDirectory, make_server
    from hermes_swarm.media_library import remember_image

    day = tmp_path / "media" / "civitai" / "2026-12-16"
    day.mkdir(parents=True)
    (day / "a.jpg").write_bytes(b"\xff\xd8one")
    remember_image(tmp_path, "civitai/2026-12-16/a.jpg", agent="civitai-expert", batch="abc12345")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=tmp_path)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/media/zip?batch=abc12345", timeout=5)
        assert denied.value.code == 401
        login = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        download = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/media/file?name=civitai/2026-12-16/a.jpg&download=1",
            headers={"Cookie": cookie},
        )
        with urllib.request.urlopen(download, timeout=5) as response:
            disposition = response.headers.get("Content-Disposition") or ""
            assert "attachment" in disposition
            assert "a.jpg" in disposition
            assert response.read().startswith(b"\xff\xd8")
    finally:
        server.shutdown()
