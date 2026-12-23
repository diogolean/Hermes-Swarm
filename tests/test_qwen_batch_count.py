"""Regression: 'I want see more 25 ultra hot picutes ...' with a saved ref must produce 25 Qwen images."""

from __future__ import annotations

from pathlib import Path

from hermes_swarm import runpod_chat as rc
from hermes_swarm import saved_refs as sr
from hermes_swarm.runpod_prompt import requested_image_count

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

DIOGO_25 = (
    "I want see more 25 ultra hot picutes from Tesflawless really hotty positions behave like a hore girl open her legs "
    "her mouth but still elegant selfies bathroom room sometimes selfie tities but sometimes clothers tead paties paties "
    "showing pussy sometimes shaved pussy but mostly panties her doggie aldo showing her black ass"
)


def test_count_parsing_handles_typos_adjectives_and_bare_counts():
    assert requested_image_count(DIOGO_25) == 25
    assert requested_image_count("more 25 ultra hot ptudes") == 25
    assert requested_image_count("25 ultra hot pictures") == 25
    assert requested_image_count("25 imagens") == 25
    assert requested_image_count("gera 25") == 25
    assert requested_image_count("quero mais 25") == 25
    assert requested_image_count("make 10 hot pics") == 10
    # unchanged behaviour
    assert requested_image_count("Gere 30 imagens ultra-realistas da Nerd Greta") == 30
    assert requested_image_count("Crie uma serie de 4 imagens adultas da Nerd Greta") == 4
    assert requested_image_count("Quero cem imagens dela") == 100
    assert requested_image_count("Uma imagem da Nerd Greta de quatro mostrando o cu") == 1
    assert requested_image_count("gera uma foto da greta") == 1
    # numbers that are not image counts
    assert requested_image_count("gera 25 segundos de video") == 0
    assert requested_image_count("ela com 25 anos") == 0
    assert requested_image_count("gera 2 videos") == 0


def _spy(monkeypatch, calls):
    def fake_qwen(home, agent, ref, prompts, mode, turn_state, opener, nsfw=None):
        calls.append({"ref": ref, "prompts": list(prompts), "mode": mode})
        marks = [f"[[herdz-image:runpod/x{i}.png]]" for i in range(len(prompts))]
        return "\n".join(marks), marks

    monkeypatch.setattr(rc, "_run_qwen_edit", fake_qwen)
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)


def test_selected_ref_25_typo_request_generates_25_prompts(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    for msg in [DIOGO_25, "more 25 ultra hot ptudes", "25 imagens dela no quarto", "gera 25"]:
        calls: list = []
        _spy(monkeypatch, calls)
        rc.complete_chat("http://x", "m", msg, opener=None, home=tmp_path, agent="runpod-expert",
                         enable_tools=True, saved_ref=ref["id"])
        assert len(calls) == 1, msg
        assert Path(calls[0]["ref"]) == sr.ref_path(tmp_path, ref["id"]), msg
        assert len(calls[0]["prompts"]) == 25, (msg, len(calls[0]["prompts"]))
        if "positions" in msg:
            # Neutral framing variations only (QWEN_VARIATIONS); no canned pose directions are injected.
            assert len(set(calls[0]["prompts"])) > 1, msg
            for prompt in calls[0]["prompts"]:
                low = prompt.lower()
                assert "opening her top" not in low and "elegant mirror selfie in the bathroom" not in low, prompt


def test_named_ref_count_is_kept(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    calls: list = []
    _spy(monkeypatch, calls)
    msg = "gera 25 imagens baseado na referência da Tess Flawless, really hotty positions, doggie"
    rc.complete_chat("http://x", "m", msg, opener=None, home=tmp_path, agent="runpod-expert", enable_tools=True)
    assert len(calls) == 1 and Path(calls[0]["ref"]) == sr.ref_path(tmp_path, ref["id"])
    assert len(calls[0]["prompts"]) == 25


def test_greta_without_ref_still_uses_lora_batch(tmp_path: Path, monkeypatch):
    sr.save_ref(tmp_path, PNG, label="Tesflawless")
    qwen: list = []
    lora: list = []

    def fake_qwen(home, agent, ref, prompts, mode, turn_state, opener, nsfw=None):
        qwen.append(prompts)
        return "", []

    def fake_batch(home, agent, turn_state, **kw):
        lora.append(kw)
        return "batch", []

    monkeypatch.setattr(rc, "_run_qwen_edit", fake_qwen)
    monkeypatch.setattr(rc, "_run_pipelined_image_batch", fake_batch)
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)
    rc.complete_chat("http://x", "m", "gera 25 imagens da Greta no quarto", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True)
    assert not qwen
    assert len(lora) == 1 and lora[0].get("character") == "greta" and lora[0].get("count") == 25, lora


def test_qwen_batch_loop_generates_every_prompt(tmp_path: Path, monkeypatch):
    """The real generate_qwen_edit loop must run once per prompt (no early stop) and report progress k/N."""
    import importlib.util
    import struct
    import zlib

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("qwen_image_edit", root / "scripts" / "qwen_image_edit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from hermes_swarm import runpod_gen as rg

    def _png(width=64, height=64):
        raw = b"".join(b"\x00" + (b"\xc8\x96\x78" * width) for _ in range(height))

        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b"")
        )

    png = _png()
    ref = tmp_path / "ref.png"
    ref.write_bytes(png)

    queued: list = []
    progress: list = []

    monkeypatch.setattr(rg, "_pod_id", lambda *a, **k: "pod")
    monkeypatch.setattr(rg, "comfy_base", lambda pod: "http://comfy")
    monkeypatch.setattr(rg, "prepare_gpu_for_comfyui", lambda *a, **k: True)
    monkeypatch.setattr(rg, "_upload_image", lambda *a, **k: "ref.png")
    monkeypatch.setattr(rg, "touch_activity", lambda *a, **k: None)

    def fake_post(opener, url, secret, body):
        queued.append(body["prompt"]["9"]["inputs"]["prompt"])
        return {"prompt_id": f"p{len(queued)}"}

    monkeypatch.setattr(rg, "_post", fake_post)
    monkeypatch.setattr(rg, "_wait_history", lambda opener, root_, pid, **k: {pid: {"outputs": {}}})
    monkeypatch.setattr(rg, "_first_output", lambda *a, **k: "out.png")
    monkeypatch.setattr(rg, "_get_bytes", lambda *a, **k: png)
    monkeypatch.setattr(rg, "remember_image", lambda *a, **k: None)
    monkeypatch.setattr(rg, "publish_chat", lambda *a, **k: None)
    monkeypatch.setattr(rg, "_post_upload_and_cleanup", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rg, "_progress", lambda home, agent, label, status, **k: progress.append((label, k.get("done"), k.get("total"))))

    prompts = rc._qwen_edit_prompts(DIOGO_25, 25)
    res = mod.generate_qwen_edit(tmp_path, "runpod-expert", str(ref), prompts, mode="fast", nsfw=True,
                                 negative=rc.QWEN_IDENTITY_NEGATIVE)
    assert len(queued) == 25
    assert len(res["paths"]) == 25
    assert len({Path(p).name for p in res["paths"]}) == 25
    assert all(Path(p).is_file() for p in res["paths"])
    assert ("RunPod Qwen-Image-Edit: generating 25/25", 24, 25) in progress
    assert ("RunPod Qwen-Image-Edit: done", 25, 25) in progress


def test_varied_request_keeps_user_scene_without_injected_poses():
    rows = rc._qwen_edit_prompts("Gere 3 imagens dela na praia em poses diferentes", 3)
    assert len(rows) == 3
    for row in rows:
        low = row.lower()
        assert "beach" in low
        for banned in ("doggie", " ass", "opening her top", "mirror selfie", "on the bed"):
            assert banned not in low, (banned, row)
    for msg in ("25 ultra hot picutes dela no parque", "3 fotos dela em posições variadas na rua",
                "make 4 different pictures of her in a cafe"):
        for row in rc._qwen_edit_prompts(msg, 4):
            low = row.lower()
            for banned in ("doggie", " ass", "opening her top", "mirror selfie"):
                assert banned not in low, (msg, banned, row)


def test_identity_negative_is_generic_for_every_reference():
    neg = rc.QWEN_IDENTITY_NEGATIVE.lower()
    assert "curly" not in neg
    for term in ("changed hair", "changed hairstyle", "changed skin tone", "different person"):
        assert term in neg, term
    assert "same hair color, length and hairstyle" in rc.QWEN_IDENTITY_LOCK
