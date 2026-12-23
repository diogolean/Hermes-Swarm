"""Two-way GPU handoff between ComfyUI and the Obliterated Ollama model."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_swarm import runpod_chat as rc
from hermes_swarm import runpod_gen as rg


class _Resp:
    def __init__(self, payload=None, status=200):
        if payload is None:
            payload = {}
        self._payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _home_with_pod(tmp_path: Path) -> Path:
    from hermes_swarm.link_store import save_api, save_ssh, set_grant

    save_api(tmp_path, ident="runpod", name="runpod", key="rk-1")
    set_grant(tmp_path, "api", "runpod", "runpod-expert", True)
    save_ssh(
        tmp_path,
        {
            "label": "pod",
            "host": "pod.example",
            "username": "root",
            "private_key": "ssh-key",
            "pod_id": "pod1",
            "agents": ["runpod-expert"],
        },
    )
    chat = tmp_path / "swarm-bot" / "runpod-chat.json"
    chat.parent.mkdir(parents=True, exist_ok=True)
    chat.write_text(
        json.dumps({"obliterated": {"id": "qwen-obliterated", "base_url": "https://pod1-19123.proxy.runpod.net/v1"}}),
        encoding="utf-8",
    )
    return tmp_path


def test_unload_obliterated_posts_keep_alive_zero(tmp_path):
    home = _home_with_pod(tmp_path)
    seen = []

    def opener(req, timeout=None):
        seen.append({"url": req.full_url, "method": req.get_method(), "body": json.loads(req.data.decode()) if req.data else None, "timeout": timeout})
        if req.full_url.endswith("/api/ps"):
            return _Resp({"models": [{"name": "qwen-obliterated"}]})
        return _Resp({})

    assert rg.unload_obliterated_vram(home, "runpod-expert", opener=opener, pod_id="pod1") is True
    assert seen[0]["url"] == "https://pod1-19123.proxy.runpod.net/api/ps"
    assert seen[1]["url"] == "https://pod1-19123.proxy.runpod.net/api/generate"
    assert seen[1]["body"]["keep_alive"] == 0
    assert seen[1]["body"]["model"] == "qwen-obliterated"
    assert seen[1]["timeout"] <= 5


def test_unload_obliterated_falls_back_to_configured_model(tmp_path):
    home = _home_with_pod(tmp_path)
    seen = []

    def opener(req, timeout=None):
        seen.append(req.full_url)
        if req.full_url.endswith("/api/ps"):
            raise OSError("ps unavailable")
        body = json.loads(req.data.decode())
        assert body["keep_alive"] == 0
        assert body["model"] == "qwen-obliterated"
        return _Resp({})

    assert rg.unload_obliterated_vram(home, "runpod-expert", opener=opener, pod_id="pod1") is True
    assert seen[-1].endswith("/api/generate")


def test_unload_failures_are_non_fatal(tmp_path):
    home = _home_with_pod(tmp_path)

    def boom(req, timeout=None):
        raise OSError("ollama down")

    assert rg.unload_obliterated_vram(home, "runpod-expert", opener=boom, pod_id="pod1") is False
    assert rg.prepare_gpu_for_comfyui(home, "runpod-expert", opener=boom, pod_id="pod1") is False
    assert rc._unload_obliterated_for_generation(home, "runpod-expert", boom) is False
    assert rc._free_pod_vram_for_planning(home, "runpod-expert", boom) is False


def test_generate_images_unloads_obliterated_before_comfy_prompt(tmp_path):
    home = _home_with_pod(tmp_path)
    events = []

    def opener(request, timeout=30):
        del timeout
        url = request.full_url
        events.append(url)
        if url.endswith("/api/ps"):
            return _Resp({"models": [{"name": "qwen-obliterated"}]})
        if url.endswith("/api/generate"):
            body = json.loads(request.data.decode())
            assert body["keep_alive"] == 0
            return _Resp({})
        if url.endswith("/prompt"):
            return _Resp({"prompt_id": "job-1"})
        if "/history/" in url:
            return _Resp({"job-1": {"outputs": {"8": {"images": [{"filename": "herdz.png"}]}}}})
        if "/view?" in url:
            return _Resp(b"\x89PNG\r\n")
        return _Resp({})

    result = rg.generate_images(
        home, "runpod-expert", ["Nerd Greta, portrait"], opener=opener, lora_name="greta", base_url="https://pod.example"
    )
    assert result["paths"]
    unload_at = next(i for i, url in enumerate(events) if url.endswith("/api/generate"))
    prompt_at = next(i for i, url in enumerate(events) if url.endswith("/prompt"))
    assert unload_at < prompt_at
    assert not any(url.endswith("/free") for url in events)


def test_generate_video_unloads_obliterated_before_comfy_prompt(tmp_path):
    home = _home_with_pod(tmp_path)
    source = tmp_path / "src.png"
    source.write_bytes(b"\x89PNG\r\n")
    events = []

    def opener(request, timeout=30):
        del timeout
        url = request.full_url
        events.append(url)
        if url.endswith("/api/ps"):
            return _Resp({"models": [{"name": "qwen-obliterated"}]})
        if url.endswith("/api/generate") or url.endswith("/upload/image"):
            return _Resp({"name": "src.png"} if url.endswith("/upload/image") else {})
        if url.endswith("/prompt"):
            return _Resp({"prompt_id": "vid-1"})
        if "/history/" in url:
            return _Resp({"vid-1": {"outputs": {"9": {"gifs": [{"filename": "clip.mp4"}]}}}})
        if "/view?" in url:
            return _Resp(b"mp4")
        return _Resp({})

    rg.generate_video(home, "runpod-expert", str(source), "slow pan", opener=opener, base_url="https://pod.example")
    unload_at = next(i for i, url in enumerate(events) if url.endswith("/api/generate"))
    prompt_at = next(i for i, url in enumerate(events) if url.endswith("/prompt"))
    assert unload_at < prompt_at
    assert not any(url.endswith("/free") for url in events)


def test_small_image_craft_frees_comfy_before_obliterated(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    events = []

    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: events.append("free") or True)
    monkeypatch.setattr(rg, "generate_images", lambda *a, **k: events.append("gen") or {
        "paths": ["/tmp/one.png"],
        "text": "[[herdz-image:runpod/one.png]]",
        "model_label": "Z-Image Turbo (RunPod)",
    })
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: {})

    def llm(msgs):
        events.append("plan")
        return json.dumps({"image_prompts": ["Nerd Greta portrait, soft daylight"]})

    ts = {
        "user_message": "uma foto da greta no parque",
        "history": [],
        "llm_call": llm,
        "agent": "runpod-expert",
        "opener": None,
    }
    text, markers = rc._execute_runpod_tool(
        home,
        "runpod-expert",
        "runpod_generate_image",
        {"prompts": ["draft"], "lora_name": "greta"},
        opener=None,
        turn_state=ts,
    )
    assert events[0] == "free"
    assert "plan" in events
    assert events.index("free") < events.index("plan")
    assert events.index("plan") < events.index("gen")
    assert markers


def test_qwen_translate_frees_comfy_before_llm(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    ref = tmp_path / "ref.png"
    ref.write_bytes(b"\x89PNG\r\n")
    events = []

    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: events.append("free") or True)
    monkeypatch.setattr(rc, "_run_qwen_edit", lambda *a, **k: (events.append("gen") or ("[[herdz-image:runpod/q.png]]", ["[[herdz-image:runpod/q.png]]"])))
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)
    monkeypatch.setattr(rc, "_llm_crafter", lambda *a, **k: (lambda msgs: events.append("translate") or "photo of the same person from the reference image, sitting in a park"))
    monkeypatch.setattr(rc, "_post_chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("chat loop should not run")))

    reply = rc.complete_chat(
        "https://example.invalid/v1",
        "qwen-obliterated",
        "usa a foto de referencia e gera ela no parque",
        opener=None,
        home=home,
        agent="runpod-expert",
        enable_tools=True,
        attachments=[str(ref)],
    )
    assert events[0] == "free"
    assert "translate" in events
    assert events.index("free") < events.index("translate")
    assert events.index("translate") < events.index("gen")
    assert "herdz-image" in reply


def test_large_image_batch_frees_comfy_then_unloads_obliterated(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    events = []
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: {})
    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: events.append("free") or True)
    monkeypatch.setattr(rg, "unload_obliterated_vram", lambda *a, **k: events.append("unload") or True)

    def llm(msgs):
        events.append("plan")
        return json.dumps({"image_prompts": [f"Scene {len(events)}-{i}, daylight" for i in range(6)]})

    def fake_gen(h, agent, prompts, **kw):
        events.append("gen")
        off = kw.get("offset", 0)
        return {
            "paths": [f"/tmp/v_{off + i}.png" for i in range(len(prompts))],
            "batch": kw.get("batch_id"),
            "text": "\n".join(f"[[herdz-image:runpod/x/v_{off + i}.png]]" for i in range(len(prompts))),
            "model_label": "Z-Image Turbo (RunPod)",
        }

    monkeypatch.setattr(rg, "generate_images", fake_gen)
    ts = {"user_message": "Gere 12 imagens da Nerd Greta", "history": [], "llm_call": llm}
    summary, markers = rc._run_pipelined_image_batch(
        home, "runpod-expert", ts, count=12, character="greta", opener=None, retry_delay=0.0
    )
    assert events[0] == "free"
    last_plan = max(i for i, item in enumerate(events) if item == "plan")
    first_unload = min(i for i, item in enumerate(events) if item == "unload")
    first_gen = min(i for i, item in enumerate(events) if item == "gen")
    assert last_plan < first_unload < first_gen
    assert events.count("free") == 1
    assert "12 images" in summary
    assert sum(1 for m in markers if m.startswith("[[herdz-image:")) == 12


def test_video_batch_frees_comfy_then_unloads_obliterated(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    events = []
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: {})
    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: events.append("free") or True)
    monkeypatch.setattr(rg, "unload_obliterated_vram", lambda *a, **k: events.append("unload") or True)

    def llm(msgs):
        events.append("plan")
        return json.dumps({"video_prompts": [
            {"image_prompt": f"Scene {i}, soft light", "motion_prompt": "slow pan"} for i in range(4)
        ]})

    def gvfp(h, agent, img, mot="", **kw):
        events.append("gen")
        return {"ok": True, "stage": "video", "text": f"[[herdz-video:runpod/v_{events.count('gen')}.mp4]]", "error": ""}

    monkeypatch.setattr(rg, "generate_video_from_prompt", gvfp)
    ts = {"user_message": "Gere 4 videos da Nerd Greta", "history": [], "user_duration": 6.0, "llm_call": llm}
    summary, markers = rc._run_pipelined_video_batch(
        home, "runpod-expert", ts, count=4, character="greta", opener=None, retry_delay=0.0
    )
    assert events[0] == "free"
    assert max(i for i, item in enumerate(events) if item == "plan") < events.index("unload") < events.index("gen")
    assert len(markers) == 4
    assert "4 videos" in summary


def test_small_video_craft_frees_comfy_before_planning(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    events = []
    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: events.append("free") or True)
    monkeypatch.setattr(
        rg,
        "generate_video_from_prompt",
        lambda *a, **k: events.append("gen") or {"ok": True, "stage": "video", "image_path": "", "video_path": "", "text": "[[herdz-video:runpod/x.mp4]]", "error": ""},
    )

    def llm(msgs):
        events.append("plan")
        return json.dumps({"image_prompt": "Nerd Greta by a window, soft light", "motion_prompt": "slow pan"})

    ts = {"user_message": "gera um video da greta na janela", "history": [], "llm_call": llm, "agent": "runpod-expert"}
    rc._run_prompt_to_video(home, "runpod-expert", ts, opener=None, motion_prompt="gera um video da greta na janela")
    assert events[0] == "free"
    assert events.index("free") < events.index("plan") < events.index("gen")


def test_unload_failure_does_not_block_image_batch(monkeypatch, tmp_path):
    home = _home_with_pod(tmp_path)
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: {})
    monkeypatch.setattr(rg, "free_comfyui_vram", lambda *a, **k: True)

    def boom(*a, **k):
        raise OSError("ollama down")

    monkeypatch.setattr(rg, "unload_obliterated_vram", boom)

    def fake_gen(h, agent, prompts, **kw):
        off = kw.get("offset", 0)
        return {
            "paths": [f"/tmp/v_{off + i}.png" for i in range(len(prompts))],
            "batch": kw.get("batch_id"),
            "text": "\n".join(f"[[herdz-image:runpod/x/v_{off + i}.png]]" for i in range(len(prompts))),
            "model_label": "Z-Image Turbo (RunPod)",
        }

    monkeypatch.setattr(rg, "generate_images", fake_gen)
    ts = {
        "user_message": "Gere 8 imagens da Nerd Greta",
        "history": [],
        "llm_call": lambda msgs: json.dumps({"image_prompts": [f"Scene {i}, daylight" for i in range(6)]}),
    }
    summary, markers = rc._run_pipelined_image_batch(
        home, "runpod-expert", ts, count=8, character="greta", opener=None, retry_delay=0.0
    )
    assert sum(1 for m in markers if m.startswith("[[herdz-image:")) == 8
    assert "8 images" in summary


def test_qwen_edit_unloads_obliterated_before_upload(monkeypatch, tmp_path):
    import importlib.util
    import struct
    import zlib

    spec = importlib.util.spec_from_file_location("qwen_image_edit_handoff", Path(__file__).resolve().parents[1] / "scripts" / "qwen_image_edit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def _png(width=64, height=64):
        raw = b"".join(b"\x00" + (b"\xc8\x96\x78" * width) for _ in range(height))
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

    png = _png()
    ref = tmp_path / "ref.png"
    ref.write_bytes(png)
    events = []

    monkeypatch.setattr(rg, "_pod_id", lambda *a, **k: "pod1")
    monkeypatch.setattr(rg, "comfy_base", lambda pod: "http://comfy")
    monkeypatch.setattr(rg, "prepare_gpu_for_comfyui", lambda *a, **k: events.append("unload") or True)
    monkeypatch.setattr(rg, "_upload_image", lambda *a, **k: events.append("upload") or "ref.png")
    monkeypatch.setattr(rg, "touch_activity", lambda *a, **k: None)
    monkeypatch.setattr(rg, "_post", lambda *a, **k: {"prompt_id": "p1"})
    monkeypatch.setattr(rg, "_wait_history", lambda *a, **k: {"p1": {"outputs": {}}})
    monkeypatch.setattr(rg, "_first_output", lambda *a, **k: "out.png")
    monkeypatch.setattr(rg, "_get_bytes", lambda *a, **k: png)
    monkeypatch.setattr(rg, "remember_image", lambda *a, **k: None)
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: None)
    monkeypatch.setattr(rg, "_post_upload_and_cleanup", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rg, "_progress", lambda *a, **k: None)

    res = mod.generate_qwen_edit(tmp_path, "runpod-expert", str(ref), ["photo of her in a park"], mode="fast")
    assert events[:2] == ["unload", "upload"]
    assert res["paths"]
