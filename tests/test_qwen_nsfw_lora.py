"""Qwen NSFW LoRA chaining, Obliterated -> NSFW activation, faithful translation and selfie framing."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from hermes_swarm import runpod_chat as rc

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location("qwen_image_edit_nsfw", ROOT / "scripts" / "qwen_image_edit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_nsfw_graph_chains_mcnl_after_lightning_fast():
    m = _load_script()
    g = m.build_graph("a.png", "p", seed=1, mode="fast", nsfw=True, nsfw_strength=0.9)
    assert g["8"]["inputs"]["lora_name"] == m.LIGHTNING
    assert g["18"]["class_type"] == "LoraLoaderModelOnly"
    assert g["18"]["inputs"]["model"] == ["8", 0]
    assert g["18"]["inputs"]["lora_name"] == m.NSFW_LORA
    assert g["18"]["inputs"]["strength_model"] == 0.9
    assert g["14"]["inputs"]["model"] == ["18", 0]


def test_nsfw_graph_quality_attaches_to_model_directly():
    m = _load_script()
    g = m.build_graph("a.png", "p", seed=1, mode="quality", nsfw=True)
    assert "8" not in g
    assert g["18"]["inputs"]["model"] == ["7", 0]
    assert g["14"]["inputs"]["model"] == ["18", 0]


def test_default_graph_unchanged_without_nsfw():
    m = _load_script()
    for mode, ref in (("fast", ["8", 0]), ("quality", ["7", 0])):
        g = m.build_graph("a.png", "p", seed=1, mode=mode)
        assert "18" not in g
        assert g["14"]["inputs"]["model"] == ref


def test_nsfw_trigger_added_once():
    m = _load_script()
    assert m.with_nsfw_trigger("photo of her") == "nsfw, photo of her"
    assert m.with_nsfw_trigger("nsfw, photo of her") == "nsfw, photo of her"


def test_cli_accepts_nsfw_flags():
    text = (ROOT / "scripts" / "qwen_image_edit.py").read_text(encoding="utf-8")
    assert '"--nsfw"' in text and '"--nsfw-strength"' in text


def test_obliterated_turn_enables_nsfw():
    assert rc.qwen_nsfw_enabled({"obliterated": True}, "ela no parque")
    assert not rc.qwen_nsfw_enabled({"obliterated": False}, "ela no parque lendo um livro")
    assert rc.qwen_nsfw_enabled({}, "ela de calcinha com o peito pra fora")
    assert rc.qwen_nsfw_enabled(None, "topless mirror selfie")


def test_run_qwen_edit_passes_nsfw_when_obliterated(monkeypatch, tmp_path):
    seen = {}

    class FakeMod:
        @staticmethod
        def generate_qwen_edit(home, agent, ref, prompts, **kw):
            seen.update(kw)
            return {"paths": [], "text": ""}

    import importlib.util as iu

    real = iu.module_from_spec

    def fake_spec(*a, **k):
        return iu.spec_from_loader("fake", loader=None)

    ref = tmp_path / "r.png"
    ref.write_bytes(b"x")
    monkeypatch.setattr(rc, "_host_path", lambda home, v: v)
    monkeypatch.setattr(iu, "spec_from_file_location", lambda *a, **k: type("S", (), {"loader": type("L", (), {"exec_module": staticmethod(lambda m: None)})()})())
    monkeypatch.setattr(iu, "module_from_spec", lambda spec: FakeMod)
    rc._run_qwen_edit(tmp_path, "runpod-expert", str(ref), ["photo of her in a park"], "fast", {"obliterated": True, "user_message": "ela no parque"}, None)
    assert seen.get("nsfw") is True
    seen.clear()
    rc._run_qwen_edit(tmp_path, "runpod-expert", str(ref), ["photo of her in a park"], "fast", {"obliterated": False, "user_message": "ela no parque"}, None)
    assert seen.get("nsfw") is False
    assert real is not None and fake_spec is not None


def test_faithful_translation_rejects_softened_llm_output():
    def soft_llm(messages):
        return "full-body mirror selfie from behind, looking over her shoulder at the mirror, in a bra and panties"

    out = rc._qwen_edit_prompts("Gera com o Qwen: ela de calcinha com o peito pra fora, de costas, Selfie", 1, soft_llm)[0]
    low = out.lower()
    assert "panties" in low and ("topless" in low or "bare breasts" in low)
    assert "bra and panties" not in low
    assert "full-body mirror selfie from behind" in low
    assert "not a collage" in low


def test_faithful_llm_translation_is_used():
    def good_llm(messages):
        return "full-body mirror selfie from behind, looking over her shoulder at the mirror, showing the skirt and panties"

    out = rc._qwen_edit_prompts("ela de costas mostrando a saia e a calcinha, selfie", 1, good_llm)[0]
    assert "showing the skirt and panties" in out


def test_llm_failure_falls_back_and_keeps_details():
    def broken(messages):
        raise RuntimeError("down")

    out = rc._qwen_edit_prompts("ela deitada na cama de lingerie vermelha", 1, broken)[0].lower()
    assert "lingerie" in out and "red" in out and "bed" in out


def test_plain_selfie_is_not_reframed():
    out = rc._qwen_edit_prompts("selfie sorrindo no carro", 1)[0].lower()
    assert "full-body mirror selfie" not in out


def test_counts_still_stripped_and_varied():
    rows = rc._qwen_edit_prompts("Gere 3 imagens dela na praia com o Qwen", 3)
    assert len(rows) == 3 and len(set(rows)) == 3
    for row in rows:
        assert "3 imagens" not in row.lower()
        assert "beach" in row.lower()
