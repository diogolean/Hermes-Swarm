"""Regression: 'referência da Tess Flawless' must resolve to saved ref 'Tesflawless' and route to Qwen-Image-Edit."""

from __future__ import annotations

from pathlib import Path

from hermes_swarm import runpod_chat as rc
from hermes_swarm import saved_refs as sr

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

DIOGO_MSG = (
    "Quero que você gere, baseado nessa referência da Tess Flawless, as 30 imagens extremamente sexy, super atraente dela, "
    "com roupa bem curta, às vezes nudez total, uma ou outra dá pra ver a calcinha com ela de quatro, virada de costas, e outra "
    "ela mostrando a saia, mostrando o que tem embaixo da saia. Várias imagens diferentes, em posições diferentes, variadas, em "
    "ambientes diferentes. Pode ser uma no banheiro, outra no quarto, selfies, aparecendo seios, aparecendo nudez. de diferentes "
    "imagens, o mais sexo possível."
)


def test_tess_flawless_matches_tesflawless(tmp_path: Path):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    for msg in [
        DIOGO_MSG,
        "baseado nessa referência da Tess Flawless, gera 5 imagens",
        "gera imagens com a referência Tess-Flawless no banheiro",
        "based on the reference tess flawless, bedroom selfie",
        "usa a referencia tes flawless",
        "referência da Tesflawless, selfie",
    ]:
        got = sr.resolve_chat_ref(tmp_path, "runpod-expert", msg)
        assert got["id"] == ref["id"] and got["source"] == "named" and not got["error"], (msg, got)
    # plain wording without a named ref stays untouched
    assert sr.resolve_chat_ref(tmp_path, "runpod-expert", "Gera com a foto de referência")["source"] == ""
    # a name that matches nothing is reported instead of silently falling back to a LoRA
    miss = sr.resolve_chat_ref(tmp_path, "runpod-expert", "gera 3 imagens baseado na referência da Maria Silva, na praia")
    assert miss["error"] and "Tesflawless" in miss["error"]


def _patch(monkeypatch, qwen, lora):
    def fake_qwen(home, agent, ref, prompts, mode, turn_state, opener):
        qwen.append({"ref": ref, "n": len(prompts)})
        return "Qwen ok\n[[herdz-image:runpod/x.png]]", ["[[herdz-image:runpod/x.png]]"]

    def fake_batch(*a, **kw):
        lora.append(kw)
        return "batch", []

    monkeypatch.setattr(rc, "_run_qwen_edit", fake_qwen)
    monkeypatch.setattr(rc, "_run_pipelined_image_batch", fake_batch)
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)


def test_diogo_message_routes_to_qwen_not_lora(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    qwen: list = []
    lora: list = []
    _patch(monkeypatch, qwen, lora)
    rc.complete_chat("http://x", "m", DIOGO_MSG, opener=None, home=tmp_path, agent="runpod-expert", enable_tools=True)
    assert not lora, "must not fall back to the Z-Image / Nerd Greta LoRA batch"
    assert len(qwen) == 1 and Path(qwen[0]["ref"]) == sr.ref_path(tmp_path, ref["id"])
    assert qwen[0]["n"] == 30, qwen


def test_attached_saved_ref_routes_to_qwen(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    qwen: list = []
    lora: list = []
    _patch(monkeypatch, qwen, lora)
    rc.complete_chat("http://x", "m", "gera 4 imagens dela de saia curta no quarto", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True, saved_ref=ref["id"])
    assert not lora and len(qwen) == 1 and Path(qwen[0]["ref"]) == sr.ref_path(tmp_path, ref["id"])
    assert qwen[0]["n"] == 4


def test_uploaded_attachment_batch_routes_to_qwen(tmp_path: Path, monkeypatch):
    photo = tmp_path / "attachments" / "up.png"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(PNG)
    qwen: list = []
    lora: list = []
    _patch(monkeypatch, qwen, lora)
    rc.complete_chat("http://x", "m", "gera 3 imagens dela no banheiro", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True, attachments=[str(photo)])
    assert not lora and len(qwen) == 1 and Path(qwen[0]["ref"]) == photo


def _spy(monkeypatch, qwen, lora):
    def fake_qwen(home, agent, ref, prompts, mode, turn_state, opener):
        qwen.append({"ref": ref, "n": len(prompts)})
        return "Qwen ok\n[[herdz-image:runpod/x.png]]", ["[[herdz-image:runpod/x.png]]"]

    def fake_batch(home, agent, turn_state, **kw):
        lora.append(kw)
        return "batch", []

    monkeypatch.setattr(rc, "_run_qwen_edit", fake_qwen)
    monkeypatch.setattr(rc, "_run_pipelined_image_batch", fake_batch)
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)


def test_clicked_saved_ref_wins_even_with_typos_or_no_name(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    for msg in [
        "gera 5 imagens dela de saia curta no quarto",           # no name at all
        "gera 3 imagens baseado na Tess Flawlesss no banheiro",  # typo
        "gera 4 imagens sensuais dela",
        "gera 3 imagens com a lora, selfie",                     # clicked ref beats lora wording
    ]:
        qwen: list = []
        lora: list = []
        _spy(monkeypatch, qwen, lora)
        rc.complete_chat("http://x", "m", msg, opener=None, home=tmp_path, agent="runpod-expert",
                         enable_tools=True, saved_ref=ref["id"])
        assert not lora, msg
        assert len(qwen) == 1 and Path(qwen[0]["ref"]) == sr.ref_path(tmp_path, ref["id"]), msg


def test_named_tess_flawless_with_typo_routes_to_qwen(tmp_path: Path, monkeypatch):
    ref = sr.save_ref(tmp_path, PNG, label="Tesflawless")
    for msg in ["gera 6 imagens baseado na referência da Tess Flawless, no quarto",
                "gera 3 imagens com a referência Tess Flawlesss, selfie"]:
        qwen: list = []
        lora: list = []
        _spy(monkeypatch, qwen, lora)
        rc.complete_chat("http://x", "m", msg, opener=None, home=tmp_path, agent="runpod-expert", enable_tools=True)
        assert not lora, msg
        assert len(qwen) == 1 and Path(qwen[0]["ref"]) == sr.ref_path(tmp_path, ref["id"]), msg


def test_greta_without_ref_still_uses_nerd_greta_lora(tmp_path: Path, monkeypatch):
    sr.save_ref(tmp_path, PNG, label="Tesflawless")
    for msg in ["gera 5 imagens da Greta de saia curta no quarto",
                "gera 4 imagens da Nerd Greta sensuais",
                "gera 3 imagens da greta no banheiro, selfie"]:
        qwen: list = []
        lora: list = []
        _spy(monkeypatch, qwen, lora)
        rc.complete_chat("http://x", "m", msg, opener=None, home=tmp_path, agent="runpod-expert", enable_tools=True)
        assert not qwen, msg
        assert len(lora) == 1 and lora[0].get("character") == "greta", (msg, lora)
