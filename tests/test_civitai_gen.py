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
        if "workflows?" in url:
            return _Body(responses["submit"])
        if url.rsplit("/", 1)[-1] == "job-1":
            return _Body(responses["poll"])
        if url.startswith("https://images.example/"):
            return _Body(b"\x89PNG\r\n" + b"fakepng")
        raise AssertionError(url)

    opener.calls = calls
    return opener


def test_request_body_is_isolated_and_clamps_quantity():
    url, body = text_to_image_request(
        prompt="Greta in daylight",
        negative_prompt="blur",
        quantity=9,
        lora=GRETA_LORA_AIR,
        lora_strength=0.7,
        trigger_word="greta",
        nsfw=True,
        seed=7,
        cfg=4,
    )
    assert "hideMatureContent=false" in url
    assert "/v2/consumer/workflows" in url
    step = body["steps"][0]
    assert step["$type"] == "textToImage"
    assert step["input"]["quantity"] == 4
    assert step["input"]["additionalNetworks"][GRETA_LORA_AIR]["strength"] == 0.7
    assert step["input"]["seed"] == 7
    empty, plain = text_to_image_request(prompt="still", quantity=0, lora="")
    assert "hideMatureContent=true" in empty
    assert plain["steps"][0]["input"]["quantity"] == 1
    assert "additionalNetworks" not in plain["steps"][0]["input"]


def test_generate_downloads_and_logs_buzz(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")
    opener = _scripted(
        {
            "submit": json.dumps({"id": "job-1", "status": "processing"}),
            "poll": json.dumps(
                {
                    "status": "succeeded",
                    "buzz": 12,
                    "steps": [{"output": {"blobs": [{"url": "https://images.example/a.png"}]}}],
                }
            ),
        }
    )
    result = generate(tmp_path, "Greta by a window", opener=opener, today="2026-12-16", timeout=5, interval=0)
    assert result["paths"]
    saved = Path(result["paths"][0])
    assert saved.parent == tmp_path / "media" / "civitai" / "2026-12-16"
    assert saved.read_bytes().startswith(b"\x89PNG")
    assert (tmp_path / "attachments" / "generated-civitai-expert" / "2026-12-16" / saved.name).is_file()
    assert "[[civitai-image:2026-12-16/" in result["text"]
    assert "/opt/data/media/civitai/2026-12-16/" in result["text"]
    assert "Buzz cost: 12" in result["text"]
    logged = capsys.readouterr().err
    assert "civitai buzz cost=12" in logged
    assert "cv-key-1" not in logged
    posted = json.loads(opener.calls[0].data.decode())
    assert posted["steps"][0]["input"]["additionalNetworks"][GRETA_LORA_AIR]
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


def test_poll_timeout(monkeypatch):
    monkeypatch.setenv("CIVITAI_API_KEY", "cv-key-1")

    def opener(request, timeout=30):
        del timeout
        if "workflows?" in request.full_url:
            return _Body(json.dumps({"id": "job-1", "status": "processing"}))
        return _Body(json.dumps({"id": "job-1", "status": "processing"}))

    with pytest.raises(CivitaiError, match="timed out"):
        generate(Path("/tmp"), "x", opener=opener, timeout=0, interval=0, sleeper=lambda _seconds: None)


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
    assert GRETA_LORA_AIR in soul
    assert "captain" not in config
    assert "civitai" in config
    assert 'toolset="civitai"' in plugin
    assert 'name="civitai_generate"' in plugin
