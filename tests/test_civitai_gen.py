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
    assert payload["model"] == "base"
    assert payload["operation"] == "createImage"
    assert payload["width"] == 832
    assert payload["height"] == 1216
    assert payload["cfgScale"] == 4
    assert payload["steps"] == 25
    assert payload["quantity"] == 4
    assert payload["negativePrompt"] == "blur"
    assert payload["seed"] == 7
    assert payload["loras"] == {GRETA_LORA_AIR: 1.0}
    assert payload["prompt"].startswith("Nerd Greta, ")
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
    assert "[[civitai-image:2026-12-16/" in result["text"]
    assert "/opt/data/media/civitai/2026-12-16/" in result["text"]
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
    assert "captain" not in config
    assert "civitai" in config
    assert 'toolset="civitai"' in plugin
    assert 'name="civitai_generate"' in plugin
