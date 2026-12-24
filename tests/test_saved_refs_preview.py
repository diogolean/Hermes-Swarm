"""Saved reference photos, large composer preview, Stop reset, and Qwen prompt cleanup."""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermes_swarm import runpod_chat as rc
from hermes_swarm import saved_refs as sr
from hermes_swarm.bot_ui import AgentDirectory, make_server

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web" / "swarm-bot"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


# ---------------------------------------------------------------- storage
def test_save_list_replace_delete(tmp_path: Path):
    ref = sr.save_ref(tmp_path, PNG, name="image.png", label="Greta")
    assert ref["label"] == "Greta"
    assert (tmp_path / "media" / "refs" / f"{ref['id']}.png").is_file()
    assert [r["label"] for r in sr.list_refs(tmp_path)] == ["Greta"]
    again = sr.save_ref(tmp_path, JPG, name="g.jpg", label="greta")
    assert again["id"] == ref["id"], "same label replaces the image and keeps the id"
    assert sr.ref_path(tmp_path, ref["id"]).suffix == ".jpg"
    blank = sr.save_ref(tmp_path, PNG, name="sophie_face.png", label="")
    assert blank["label"] == "sophie face"
    assert sr.find_by_label(tmp_path, "GRETA")["id"] == ref["id"]
    assert sr.delete_ref(tmp_path, ref["id"]) is True
    assert sr.ref_path(tmp_path, ref["id"]) is None
    assert sr.delete_ref(tmp_path, "../../etc") is False
    index = json.loads((tmp_path / "swarm-bot" / "saved-refs.json").read_text())
    assert [r["label"] for r in index["refs"]] == ["sophie face"]


def test_save_rejects_non_images(tmp_path: Path):
    with pytest.raises(sr.SavedRefError):
        sr.save_ref(tmp_path, b"hello world", name="a.txt", label="x")


def test_natural_language_resolution(tmp_path: Path):
    greta = sr.save_ref(tmp_path, PNG, label="greta")
    sophie = sr.save_ref(tmp_path, JPG, label="sophie")
    for msg in ["use ref greta com o Qwen: praia", "Gera com o Qwen com a ref greta: x", "use the saved ref greta"]:
        got = sr.resolve_chat_ref(tmp_path, "runpod-expert", msg)
        assert got["path"] and got["id"] == greta["id"] and got["source"] == "named", msg
    got = sr.resolve_chat_ref(tmp_path, "runpod-expert", "com a ref sophie: y")
    assert got["id"] == sophie["id"]
    missing = sr.resolve_chat_ref(tmp_path, "runpod-expert", "use ref nobody: y")
    assert missing["error"] and "nobody" in missing["error"]
    # attachment wins over a name in text
    assert sr.resolve_chat_ref(tmp_path, "runpod-expert", "use ref greta", has_attachments=True)["path"] == ""
    # same photo before anything was used -> clear error
    assert sr.resolve_chat_ref(tmp_path, "runpod-expert", "gera outra com o Qwen usando a mesma foto: z")["error"]
    sr.remember_last(tmp_path, "runpod-expert", sr.ref_path(tmp_path, sophie["id"]), label="sophie", ref_id=sophie["id"])
    for msg in ["gera outra com o Qwen usando a mesma foto: z", "same ref please", "com a mesma referência", "same photo"]:
        got = sr.resolve_chat_ref(tmp_path, "runpod-expert", msg)
        assert got["source"] == "same" and Path(got["path"]).is_file(), msg
    # composer selection
    sel = sr.resolve_chat_ref(tmp_path, "runpod-expert", "na praia", saved_ref=greta["id"])
    assert sel["source"] == "selected" and sel["explicit"]
    assert sr.resolve_chat_ref(tmp_path, "runpod-expert", "x", saved_ref="deadbeef00")["error"]
    # plain reference-photo wording is not a saved-ref request
    assert sr.resolve_chat_ref(tmp_path, "runpod-expert", "Gera com a foto de referência")["source"] == ""


def test_last_used_attachment_is_copied(tmp_path: Path):
    staged = tmp_path / "attachments" / "a.png"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(PNG)
    sr.remember_last(tmp_path, "runpod-expert", str(staged))
    staged.unlink()
    last = sr.last_ref(tmp_path, "runpod-expert")
    assert last and Path(last["path"]).is_file()
    assert (tmp_path / "media" / "refs").resolve() in Path(last["path"]).resolve().parents


# ---------------------------------------------------------------- chat routing
def _patch_qwen(monkeypatch, calls):
    def fake(home, agent, ref, prompts, mode, turn_state, opener):
        calls.append({"ref": ref, "prompts": list(prompts), "mode": mode})
        return "Qwen ok\n[[herdz-image:runpod/x.png]]", ["[[herdz-image:runpod/x.png]]"]

    monkeypatch.setattr(rc, "_run_qwen_edit", fake)


def test_chat_uses_named_and_same_ref(tmp_path: Path, monkeypatch):
    greta = sr.save_ref(tmp_path, PNG, label="greta")
    calls: list = []
    _patch_qwen(monkeypatch, calls)
    rc.complete_chat("http://x", "m", "Gere 3 imagens com a ref greta: na praia", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True)
    assert len(calls) == 1
    assert Path(calls[0]["ref"]) == sr.ref_path(tmp_path, greta["id"])
    assert len(calls[0]["prompts"]) == 3
    assert all(("na praia" in p or "beach" in p.lower()) and "ref greta" not in p for p in calls[0]["prompts"])  # scene may be translated to English
    # remembered as last -> "mesma foto"
    rc.complete_chat("http://x", "m", "gera outra com o Qwen usando a mesma foto: na piscina", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True)
    assert len(calls) == 2 and Path(calls[1]["ref"]) == sr.ref_path(tmp_path, greta["id"])
    # composer selection routes to Qwen even without saying Qwen
    rc.complete_chat("http://x", "m", "ela no escritório", opener=None, home=tmp_path,
                     agent="runpod-expert", enable_tools=True, saved_ref=greta["id"])
    assert len(calls) == 3 and Path(calls[2]["ref"]) == sr.ref_path(tmp_path, greta["id"])


def test_chat_reports_unknown_ref(tmp_path: Path, monkeypatch):
    calls: list = []
    _patch_qwen(monkeypatch, calls)
    monkeypatch.setattr(rc, "_finish_turn", lambda home, agent, text, ts, markers, **kw: text)
    reply = rc.complete_chat("http://x", "m", "use ref ghost com o Qwen: x", opener=None, home=tmp_path,
                             agent="runpod-expert", enable_tools=True)
    assert not calls and "ghost" in reply


# ---------------------------------------------------------------- HTTP API
def _login(port: int) -> str:
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def _req(port, path, cookie="", method="GET", data=None, ctype="application/json"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if data is not None:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.read(), response.headers.get("Content-Type")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type")


def test_refs_api(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "k", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        assert _req(port, "/api/refs")[0] == 401
        cookie = _login(port)
        status, body, _ = _req(port, "/api/refs", cookie)
        assert status == 200 and json.loads(body) == {"refs": []}
        boundary = "----refs"
        data = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"label\"\r\n\r\ngreta\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"image.png\"\r\n"
            "Content-Type: image/png\r\n\r\n"
        ).encode() + PNG + f"\r\n--{boundary}--\r\n".encode()
        status, body, _ = _req(port, "/api/refs", cookie, "POST", data, f"multipart/form-data; boundary={boundary}")
        assert status == 200, body
        ref = json.loads(body)["ref"]
        assert ref["label"] == "greta"
        status, body, _ = _req(port, "/api/refs", cookie)
        assert [r["id"] for r in json.loads(body)["refs"]] == [ref["id"]]
        status, body, ctype = _req(port, f"/api/refs/{ref['id']}/image", cookie)
        assert status == 200 and body == PNG and ctype == "image/png"
        assert _req(port, "/api/refs/../../etc/image", cookie)[0] == 404
        status, _, _ = _req(port, f"/api/refs/{ref['id']}", cookie, "DELETE")
        assert status == 200
        assert json.loads(_req(port, "/api/refs", cookie)[1]) == {"refs": []}
        assert _req(port, f"/api/refs/{ref['id']}", cookie, "DELETE")[0] == 404
        assert not list((home / "media" / "refs").glob("*")) if (home / "media" / "refs").exists() else True
    finally:
        server.shutdown()


# ---------------------------------------------------------------- composer UI
def test_composer_large_preview_and_saved_refs_ui():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert 'id="saved-refs"' in html and 'id="saved-refs-toggle"' in html and ">Refs <" in html
    assert "Save Ref" in js and "data-save-ref" in js and "is-large" in js
    assert "saved_ref: savedRefForTurn" in js
    assert ".attach-list li.has-thumb.is-large .attach-thumb" in css
    assert "height: 160px" in css
    assert ".saved-refs-list" in css and "overflow-x: hidden" in css
    assert "CLOUD GPU OFF" in html or "CLOUD GPU ON" in html


# ---------------------------------------------------------------- Stop reset
def test_stop_resets_synth_card_and_stop_button():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    stop_fn = js[js.index("async function stopActiveChat()"):]
    stop_fn = stop_fn[: stop_fn.index("\n}\n")]
    assert "markSynthStopped(chat.agent)" in stop_fn
    assert "setComposerBusy(" in stop_fn
    assert "function markSynthStopped" in js and "function synthStoppedFor" in js
    assert "if (synthStoppedFor(agent) && !isFinal)" in js
    assert "clearSynthStopped(state.current);" in js
    assert "if (chat.stopping) {" in js


def test_cancel_publishes_stopped_and_suppresses_late_progress(tmp_path: Path):
    from hermes_swarm import media_library as ml

    ml.publish_chat(tmp_path, "civitai-expert", "", kind="progress", fields={"label": "Sending prompt to Civitai"})
    ml.publish_stopped(tmp_path, "civitai-expert")
    ml.publish_chat(tmp_path, "civitai-expert", "", kind="progress", fields={"label": "Saving image"})
    ml.publish_chat(tmp_path, "civitai-expert", "[[herdz-image:civitai/x.jpg]]", kind="image")
    _, events = ml.read_live(tmp_path, "civitai-expert", 0)
    labels = [e.get("label") for e in events if e.get("kind") == "progress"]
    assert labels == ["Sending prompt to Civitai", "Stopped"]
    assert any(e.get("kind") == "image" for e in events), "finished image is still delivered"
    ml.clear_agent_stopped(tmp_path, "civitai-expert")
    ml.publish_chat(tmp_path, "civitai-expert", "", kind="progress", fields={"label": "Sending prompt to Civitai"})
    _, events = ml.read_live(tmp_path, "civitai-expert", 0)
    assert [e.get("label") for e in events if e.get("kind") == "progress"][-1] == "Sending prompt to Civitai"


# ---------------------------------------------------------------- Qwen prompt cleanup
def test_qwen_prompt_strips_count_and_triggers():
    assert rc.clean_qwen_scene_prompt("Gere 3 imagens da Nerd Greta na praia com o Qwen") == "da Nerd Greta na praia"
    assert rc.clean_qwen_scene_prompt("Gera com o Qwen: sentada no sofá lendo um livro") == "sentada no sofá lendo um livro"
    assert rc.clean_qwen_scene_prompt("Generate 3 photos with the reference photo of her in a red dress, 20 steps") == "photo of her in a red dress"
    assert rc.clean_qwen_scene_prompt("use ref greta com o Qwen: no parque") == "no parque"
    assert "mesma" not in rc.clean_qwen_scene_prompt("gera outra com o Qwen usando a mesma foto: de biquíni na piscina")
    kept = rc.clean_qwen_scene_prompt("photo of the same person from the reference image, in a cafe")
    assert "reference image" in kept


def test_qwen_single_frame_and_distinct_variations():
    rows = rc._qwen_edit_prompts("Gere 3 imagens dela na praia com o Qwen", 3)
    assert len(rows) == 3 and len(set(rows)) == 3
    for row in rows:
        assert "3 imagens" not in row.lower() and "qwen" not in row.lower()
        assert "not a collage" in row
    one = rc._qwen_edit_prompts("Gera com o Qwen: no parque", 1)
    assert len(one) == 1 and "not a collage" in one[0]
    dup = rc.vary_qwen_prompts(["photo of the same person from the reference image, in a cafe"] * 3)
    assert len(set(dup)) == 3 and all("not a collage" in p for p in dup)


def test_qwen_negative_prompt_blocks_collages():
    spec = importlib.util.spec_from_file_location("qwen_image_edit", ROOT / "scripts" / "qwen_image_edit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "triptych" in mod.SINGLE_FRAME_NEGATIVE and "split screen" in mod.SINGLE_FRAME_NEGATIVE
    for mode in ("fast", "quality"):
        graph = mod.build_graph("ref.png", "scene", seed=1, mode=mode, width=832, height=1216)
        neg = graph["10"]["inputs"]["prompt"]
        assert "collage, triptych, diptych, split screen, grid" in neg, mode


def test_media_tab_reference_actions():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "${refsBlock}<div class=\"lib-filters media-buckets\">" in js
    assert 'const refsBlock = bucket === "output" ? "" : mediaRefsHtml();' in js
    assert ">Use as Ref</button>" in js and ">Save as Ref</button>" in js
    assert ">Upload Ref</button>" in js and "References</p>" in js
    assert "async function mediaUseAsRef" in js and "async function mediaSaveAsRef" in js
    assert ".media-ref-actions" in css and ".media-refs" in css


# ---------------------------------------------------------------- t735u polish
def test_user_input_images_recorded_and_attached(tmp_path: Path):
    src = tmp_path / "upload.png"
    src.write_bytes(PNG)
    urls = sr.record_user_inputs(tmp_path, "runpod-expert", "42", [str(src)], ["greta.png"])
    assert urls == ["/api/media/file?name=inputs/42-0.png"]
    assert (tmp_path / "media" / "inputs" / "42-0.png").read_bytes() == PNG
    rows = [{"id": "41", "role": "assistant", "text": "x"}, {"id": "42", "role": "user", "text": "edit this"}]
    sr.attach_user_inputs(tmp_path, rows)
    assert rows[1]["input_images"] == [{"url": "/api/media/file?name=inputs/42-0.png", "label": "greta.png"}]
    assert "input_images" not in rows[0]
    # Non-image attachments are ignored; unknown message id records nothing.
    txt = tmp_path / "a.txt"
    txt.write_text("hi")
    assert sr.record_user_inputs(tmp_path, "runpod-expert", "43", [str(txt)]) == []
    assert sr.record_user_inputs(tmp_path, "runpod-expert", "", [str(src)]) == []


def test_user_bubble_renders_input_images_and_js_wiring():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "function userInputImagesHtml(item)" in js
    assert "const copy = `${inputs}<span class=\"bubble-user-copy\">${body}</span>`;" in js
    assert "userTurnInputImages(attachments, savedRefForTurn)" in js
    assert "{ role: \"user\", text: shown, local: true, input_images: turnInputImages }" in js
    assert ".bubble-user-inputs" in css and ".bubble-user-input img" in css
    ui = (ROOT / "src" / "hermes_swarm" / "bot_ui.py").read_text(encoding="utf-8")
    assert "self._record_user_input_images(Path(home), profile, user_row_id, runpod_attachments)" in ui
    assert "attach_user_inputs(Path(home), messages)" in ui


def test_media_tab_larger_thumbnails():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert 'class="saved-refs-list media-refs-grid"' in js
    assert ".info-body .media-grid {\n  grid-template-columns: repeat(auto-fill, minmax(min(150px, 100%), 1fr));" in css
    assert ".media-refs .media-refs-grid .saved-ref-chip img" in css
    assert ".info-body .media-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }" in css


def test_qwen_clean_output_markers_only():
    script = (ROOT / "scripts" / "qwen_image_edit.py").read_text(encoding="utf-8")
    rc_src = Path(rc.__file__).read_text(encoding="utf-8")
    assert "Clean output convention: the chat reply carries only the generated image markers." in rc_src
    assert "# Clean output: no \"batch done\" text card" in script
    assert 'markers[-1], kind="image"' in script or "markers[-1]" in script
