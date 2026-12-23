import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hermes_swarm import runpod_prompt as rp  # noqa: E402
from hermes_swarm import runpod_chat as rc  # noqa: E402
from hermes_swarm import runpod_gen as rg  # noqa: E402
from hermes_swarm import media_library as ml  # noqa: E402
from hermes_swarm import hermes_transcript as ht  # noqa: E402

USER_VIDEO = ("Voce tem acesso ao nosso contexto, runpod e loRAS? pode gerar um video adulto da NERD GRETA? "
              "Queremos ela de quatro de saia mostrando o cu 6 segundos")


class PromptCraftTests(unittest.TestCase):
    def test_fallback_strips_chat_and_translates(self):
        out = rp.fallback_prompts(USER_VIDEO, character="greta", kind="video")
        img = out["image_prompt"].lower()
        self.assertIn("nerd greta", img)
        self.assertIn("on all fours", img)
        self.assertIn("skirt", img)
        self.assertIn("asshole", img)
        self.assertIn("large bust", img)
        for bad in ("voce", "acesso", "pode gerar", "6 segundos", "?", "lo ras"):
            self.assertNotIn(bad, img)
        self.assertTrue(out["motion_prompt"])

    def test_mock_llm_video(self):
        seen = {}

        def llm(messages):
            seen["system"] = messages[0]["content"]
            return json.dumps({
                "image_prompt": "Nerd Greta, on all fours on a bed, wearing a short skirt lifted up, showing her ass, looking back at the camera, bedroom lighting",
                "motion_prompt": "She slowly sways her hips on all fours, camera slowly pushes in from behind",
            })

        out = rp.craft_prompts(USER_VIDEO, character="greta", kind="video", tool_prompts=[USER_VIDEO], llm_call=llm)
        self.assertEqual(out["source"], "llm")
        self.assertIn("on all fours", out["image_prompt"])
        self.assertIn("sways", out["motion_prompt"])
        self.assertIn("Never censor", seen["system"])

    def test_llm_returning_portuguese_falls_back(self):
        out = rp.craft_prompts(USER_VIDEO, character="greta", kind="video", llm_call=lambda m: json.dumps({"image_prompt": USER_VIDEO, "motion_prompt": "x"}))
        self.assertEqual(out["source"], "fallback")
        self.assertNotIn("Voce", out["image_prompt"])

    def test_llm_exception_falls_back(self):
        def boom(m):
            raise TimeoutError("slow")
        out = rp.craft_prompts(USER_VIDEO, character="greta", kind="video", llm_call=boom)
        self.assertEqual(out["source"], "fallback")

    def test_batch_count(self):
        user = "Crie uma serie de 4 imagens adultas da Nerd Greta de lingerie no quarto"
        self.assertEqual(rp.requested_image_count(user), 4)

        def llm(messages):
            self.assertIn("exactly 4", messages[0]["content"])
            return json.dumps({"image_prompts": [
                "Nerd Greta in black lingerie sitting on a bed, soft light",
                "Nerd Greta in red lingerie standing by a window, night",
            ]})
        out = rp.craft_prompts(user, character="greta", kind="image", count=4, llm_call=llm)
        self.assertEqual(len(out["image_prompts"]), 4)
        self.assertEqual(len(set(out["image_prompts"])), 4)

    def test_character_spec_added(self):
        out = rp.craft_prompts("uma foto dela sorrindo", character="greta", kind="image",
                               llm_call=lambda m: json.dumps({"image_prompts": ["A young woman smiling at the camera in a cafe"]}))
        self.assertTrue(out["image_prompts"][0].startswith("Nerd Greta,"))


class VideoFlowPromptTests(unittest.TestCase):
    def test_source_image_prompt_not_raw_user(self):
        captured = {}

        def fake_gvfp(home, agent, image_prompt, motion_prompt="", **kw):
            captured["image"] = image_prompt
            captured["motion"] = motion_prompt
            return {"ok": True, "stage": "video", "image_path": "", "video_path": "", "text": "[[herdz-video:runpod/x.mp4]]", "error": ""}

        orig = rg.generate_video_from_prompt
        rg.generate_video_from_prompt = fake_gvfp
        try:
            ts = {
                "user_message": USER_VIDEO,
                "history": [],
                "llm_call": lambda m: json.dumps({
                    "image_prompt": "Nerd Greta, on all fours, wearing a skirt, showing her ass, view from behind",
                    "motion_prompt": "Slow hip sway, camera static",
                }),
            }
            rc._run_prompt_to_video(Path(tempfile.mkdtemp()), "runpod-expert", ts, opener=None, motion_prompt=USER_VIDEO)
        finally:
            rg.generate_video_from_prompt = orig
        self.assertNotIn("Voce tem acesso", captured["image"])
        self.assertIn("on all fours", captured["image"])
        self.assertEqual(captured["motion"], "Slow hip sway, camera static")


class ProgressTests(unittest.TestCase):
    def test_started_at_stable_and_fields_published(self):
        events = []
        orig = rg.publish_chat
        rg.publish_chat = lambda home, agent, text, kind, key="", fields=None: events.append(dict(fields or {})) or {}
        try:
            rg._GEN_CLOCK.clear()
            s1 = rg.generation_started("t-agent", new=True)
            rg._progress(Path("/tmp"), "t-agent", "RunPod: generating 1/1", "running", stage="image", model="Z-Image Turbo")
            s2 = rg.generation_started("t-agent")
            rg._progress(Path("/tmp"), "t-agent", "RunPod Wan 2.2: generating video...", "running", stage="video", model="Wan 2.2")
            rg._progress(Path("/tmp"), "t-agent", "RunPod Wan 2.2: video done", "done", stage="video", model="Wan 2.2")
        finally:
            rg.publish_chat = orig
        self.assertEqual(s1, s2)
        self.assertEqual([e["started_at"] for e in events], [s1, s1, s1])
        self.assertEqual(events[1]["label"], "RunPod Wan 2.2: generating video...")
        self.assertEqual(events[1]["stage"], "video")
        self.assertEqual(events[2]["status"], "done")

    def test_media_library_keeps_started_at(self):
        home = Path(tempfile.mkdtemp())
        orig = ml._captain, ml._token
        ml._captain = lambda a: False
        ml._token = lambda a: True
        try:
            ev = ml.publish_chat(home, "runpod-expert", "", kind="progress", fields={"label": "RunPod Wan 2.2: generating video...", "status": "running", "started_at": 123.5, "stage": "video"})
        finally:
            ml._captain, ml._token = orig
        self.assertEqual(ev.get("started_at"), 123.5)
        self.assertEqual(ev.get("stage"), "video")


@unittest.skipUnless(hasattr(ht, "append_user_message") and hasattr(ht, "reorder_generation_notes"), "live transcript helpers are not on this branch")
class OrderingTests(unittest.TestCase):
    def _db(self):
        d = Path(tempfile.mkdtemp()) / "state.db"
        c = sqlite3.connect(d)
        c.execute("create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer, platform_message_id text)")
        c.commit()
        c.close()
        return d

    def test_early_user_then_notes_order_and_no_duplicate(self):
        db = self._db()
        ht.append_user_message(db, "s1", USER_VIDEO, key="panel-user:run1")
        ht.append_assistant_note(db, "s1", "[[herdz-image:runpod/a.png]]\nModel: Z-Image Turbo (RunPod)", key="k1")
        ht.append_turn(db, "s1", USER_VIDEO, "Done\n[[herdz-video:runpod/a.mp4]]", run_id="run1")
        rows = ht.read_transcript_page(db, "s1", limit=50)["messages"]
        roles = [(r["role"], r["text"][:20]) for r in rows]
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "assistant"], roles)
        self.assertEqual(sum(1 for r in rows if r["role"] == "user"), 1)

    def test_old_history_reordered(self):
        lines = [
            {"id": "1", "role": "user", "text": "oi"},
            {"id": "2", "role": "assistant", "text": "Ola!"},
            {"id": "3", "role": "assistant", "text": "Input prompt (Z-Image Turbo (RunPod) - Nerd Greta):\nVoce tem acesso..."},
            {"id": "4", "role": "assistant", "text": "[[herdz-image:runpod/a.png]]\nModel: Z-Image Turbo (RunPod)"},
            {"id": "5", "role": "user", "text": USER_VIDEO},
            {"id": "6", "role": "assistant", "text": "Workflow...\n[[herdz-video:runpod/a.mp4]]"},
        ]
        out = ht.reorder_generation_notes(lines)
        self.assertEqual([r["id"] for r in out], ["1", "2", "5", "3", "4", "6"])

    def test_normal_history_unchanged(self):
        lines = [
            {"id": "1", "role": "user", "text": "a"},
            {"id": "2", "role": "assistant", "text": "b"},
            {"id": "3", "role": "user", "text": "c"},
            {"id": "4", "role": "assistant", "text": "d"},
        ]
        self.assertEqual(ht.reorder_generation_notes(lines), lines)


if __name__ == "__main__":
    unittest.main()


class CountAndExplicitTests(unittest.TestCase):
    U = "Uma imagem da Nerd Greta de quatro mostrando o cu"

    def test_singular_count_is_one(self):
        self.assertEqual(rp.requested_image_count(self.U), 1)
        self.assertEqual(rp.requested_image_count("gera uma foto da greta"), 1)
        self.assertFalse(rp.requests_multiple_images(self.U))
        self.assertTrue(rp.requests_multiple_images("gere imagens da greta"))
        self.assertEqual(rp.requested_image_count("Crie uma serie de 4 imagens adultas da Nerd Greta"), 4)

    def test_singular_request_produces_one_prompt_even_if_llm_returns_two(self):
        def llm(messages):
            return json.dumps({"image_prompts": [
                "Nerd Greta on all fours, showcasing her round, full backside, wearing a simple white bra and matching underwear, soft lighting",
                "Nerd Greta on all fours, with her backside prominently displayed, wearing only her black underwear",
            ]})
        out = rp.craft_prompts(self.U, character="greta", kind="image", count=1, tool_prompts=["draft one", "draft two"], llm_call=llm)
        self.assertEqual(len(out["image_prompts"]), 1)
        fb = rp.craft_prompts(self.U, character="greta", kind="image", count=1, tool_prompts=["draft one is long", "draft two is long"])
        self.assertEqual(len(fb["image_prompts"]), 1)

    def test_chat_count_does_not_follow_tool_drafts(self):
        import inspect
        src = inspect.getsource(rc._execute_runpod_tool)
        self.assertIn("requests_multiple_images", src)

    def test_no_duplicated_character_description(self):
        spec = rp.GRETA_SPEC
        echoed = (spec + ", A young adult woman with fair skin and freckles, brown hair in a messy bun, wearing black "
                  "rectangular thick-rimmed glasses, with a curvy figure, large bust, slim waist, and wide hips with a "
                  "full round butt. She is on all fours.")
        out = rp.strip_character_echo(echoed, spec)
        self.assertEqual(out.lower().count("freckles"), 1, out)
        self.assertIn("on all fours", out)
        self.assertNotIn("buttShe", out)

        def llm(messages):
            self.assertIn("ONLY the scene", messages[0]["content"])
            return json.dumps({"image_prompts": ["Nerd Greta, " + spec.split(",", 1)[1].strip() + ", standing on a beach smiling"]})
        res = rp.craft_prompts("uma imagem da greta na praia", character="greta", kind="image", count=1, llm_call=llm)
        self.assertLessEqual(res["image_prompts"][0].lower().count("nerd greta"), 1, res["image_prompts"][0])

    def test_explicit_terms_literal(self):
        def llm(messages):
            self.assertIn("asshole", messages[0]["content"])
            return json.dumps({"image_prompts": [
                "Nerd Greta on all fours, showcasing her round, full backside, wearing a simple white bra and matching underwear, soft lighting"]})
        out = rp.craft_prompts(self.U, character="greta", kind="image", count=1, llm_call=llm)
        img = out["image_prompts"][0].lower()
        self.assertIn("asshole", img)
        self.assertIn("nude", img)
        for bad in ("backside", "rear end", "underwear", "bra"):
            self.assertNotIn(bad, img, img)
        fb = rp.fallback_prompts(self.U, character="greta", kind="image", count=1)["image_prompts"][0].lower()
        self.assertIn("asshole", fb)
        self.assertIn("on all fours", fb)

    def test_clothed_request_keeps_clothes(self):
        msg = "video da nerd greta de quatro de saia mostrando o cu"
        out = rp.enforce_explicit("Nerd Greta on all fours wearing a skirt, showing her bare asshole and anus clearly visible", msg)
        self.assertIn("skirt", out)
        self.assertNotIn("completely nude", out)


@unittest.skipUnless(hasattr(ht, "append_assistant_note"), "live transcript helpers are not on this branch")
class DeleteAndDedupeTests(unittest.TestCase):
    def _home(self):
        home = Path(tempfile.mkdtemp())
        d = home / "profiles" / "runpod-expert"
        d.mkdir(parents=True)
        db = d / "state.db"
        c = sqlite3.connect(db)
        c.execute("create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer, platform_message_id text)")
        c.commit()
        c.close()
        return home, db

    def _rows(self, db):
        c = sqlite3.connect(db)
        rows = c.execute("select id, role, content, active from messages order by id").fetchall()
        c.close()
        return rows

    def test_delete_media_card_removes_all_copies_permanently(self):
        from hermes_swarm.bot_agents import Agent
        home, db = self._home()
        sid = "s1"
        a = "runpod/2026-12-20/72d3a4c53704.png"
        b = "runpod/2026-12-20/fdb82131c49f.png"
        ht.append_assistant_note(db, sid, "Uma imagem".replace("Uma imagem", "placeholder"), key="")
        c = sqlite3.connect(db)
        c.execute("delete from messages")
        c.execute("insert into messages (session_id, role, content, active, platform_message_id) values (?, 'user', 'Uma imagem da Nerd Greta', 1, 'panel-user:x')", (sid,))
        c.execute("insert into messages (session_id, role, content, active, platform_message_id) values (?, 'assistant', ?, 1, 'runpod:b1:a')", (sid, f"[[herdz-image:{a}]]\nModel: Z-Image Turbo (RunPod)"))
        c.execute("insert into messages (session_id, role, content, active, platform_message_id) values (?, 'assistant', ?, 1, 'runpod:b1:b')", (sid, f"[[herdz-image:{b}]]\nModel: Z-Image Turbo (RunPod)"))
        c.execute("insert into messages (session_id, role, content, active, platform_message_id) values (?, 'assistant', ?, 1, 'runpod:zip:b1')", (sid, "RunPod batch done (2/2).\nModel: Z-Image Turbo (RunPod)\n[[herdz-zip:batch=b1&agent=runpod-expert]]"))
        c.execute("insert into messages (session_id, role, content, active) values (?, 'assistant', ?, 1)", (sid, f"Aqui estao as imagens:\n\n![Nerd Greta](herdz-image:{a})\n\n![Nerd Greta](herdz-image:{b})\n\n[[herdz-zip:batch=b1&agent=runpod-expert]]\n[[herdz-image:{a}]]\n[[herdz-image:{b}]]"))
        c.commit()
        live_id = c.execute("select id from messages where platform_message_id = 'runpod:b1:a'").fetchone()[0]
        c.close()
        agent = Agent(id="runpod-expert", name="Runpod Expert", description="", instructions="")
        ht.delete_panel_message(home, agent, str(live_id), profile="runpod-expert", session_id=sid)
        rows = self._rows(db)
        active_text = "\n".join(r[2] for r in rows if r[3] == 1)
        self.assertNotIn(a, active_text)
        self.assertIn(b, active_text)
        page = ht.read_transcript_page(db, sid, limit=50)["messages"]
        self.assertFalse(any(a in r["text"] for r in page))
        # second delete of the other image removes it too
        c = sqlite3.connect(db)
        other_id = c.execute("select id from messages where platform_message_id = 'runpod:b1:b'").fetchone()[0]
        c.close()
        ht.delete_panel_message(home, agent, str(other_id), profile="runpod-expert", session_id=sid)
        page = ht.read_transcript_page(db, sid, limit=50)["messages"]
        self.assertFalse(any(b in r["text"] for r in page), page)

    def test_read_dedupes_media_within_turn(self):
        home, db = self._home()
        sid = "s1"
        a = "runpod/x/a.png"
        ht.append_assistant_note(db, sid, "u", key="")
        c = sqlite3.connect(db)
        c.execute("delete from messages")
        c.execute("insert into messages (session_id, role, content, active) values (?, 'user', 'uma imagem', 1)", (sid,))
        c.execute("insert into messages (session_id, role, content, active) values (?, 'assistant', ?, 1)", (sid, f"[[herdz-image:{a}]]\nModel: Z-Image Turbo (RunPod)"))
        c.execute("insert into messages (session_id, role, content, active) values (?, 'assistant', ?, 1)", (sid, f"Aqui esta:\n\n![](herdz-image:{a})\n\n[[herdz-image:{a}]]"))
        c.commit()
        c.close()
        page = ht.read_transcript_page(db, sid, limit=50)["messages"]
        self.assertEqual(sum(r["text"].count(f"[[herdz-image:{a}]]") for r in page), 1, page)

    def test_final_reply_drops_saved_live_copies(self):
        home, db = self._home()
        sid = "swarm-runpod-expert"
        a = "runpod/x/a.png"
        c = sqlite3.connect(db)
        c.execute("insert into messages (session_id, role, content, active, platform_message_id) values (?, 'assistant', ?, 1, 'runpod:b:a')", (sid, f"[[herdz-image:{a}]]\nModel: Z"))
        c.commit()
        c.close()
        out = rc.drop_saved_media_copies(home, "runpod-expert", f"Aqui esta:\n\n![](herdz-image:{a})\n\n[[herdz-image:{a}]]")
        self.assertNotIn("[[herdz-image", out)
        self.assertNotIn("](herdz-image", out)
        self.assertIn("Aqui esta", out)


class LargeBatchPipelineTests(unittest.TestCase):
    def test_large_counts_and_video_counts(self):
        self.assertEqual(rp.requested_image_count("Gere 30 imagens ultra-realistas da Nerd Greta"), 30)
        self.assertEqual(rp.requested_image_count("Gere 100 imagens da Nerd Greta"), 100)
        self.assertEqual(rp.requested_image_count("Crie 200 fotos variadas"), 200)
        self.assertEqual(rp.requested_image_count("Gere 300 imagens"), rp.MAX_BATCH_COUNT)
        self.assertEqual(rp.requested_image_count("Quero cem imagens dela"), 100)
        self.assertEqual(rp.requested_image_count("Quero duzentas fotos dela"), 200)
        self.assertEqual(rp.requested_image_count("Uma imagem da Nerd Greta"), 1)
        self.assertEqual(rp.requested_video_count("Gere 5 videos curtos da Nerd Greta"), 5)
        self.assertEqual(rp.requested_video_count("Gere 12 vídeos variados"), 12)
        self.assertEqual(rp.requested_video_count("um video da greta"), 1)

    def test_fast_path_batch_detection(self):
        self.assertEqual(rc._should_fast_path_batch("Gere 30 imagens ultra-realistas da Nerd Greta"), ("image", 30))
        self.assertEqual(rc._should_fast_path_batch("Crie 100 imagens variadas"), ("image", 100))
        self.assertEqual(rc._should_fast_path_batch("Gere 4 videos da Nerd Greta"), ("video", 4))
        self.assertIsNone(rc._should_fast_path_batch("Uma imagem da Nerd Greta"))
        self.assertIsNone(rc._should_fast_path_batch("Me fala como eu poderia pedir 30 imagens"))
        self.assertIsNone(rc._should_fast_path_batch("Nao gere 30 imagens agora"))
        self.assertIsNone(rc._should_fast_path_batch("Qual o status do pod?"))

    def test_30_item_chunking_uses_5_calls_of_6_with_prior_summaries(self):
        calls = []

        def llm(messages):
            idx = len(calls)
            calls.append(messages)
            return json.dumps({
                "image_prompts": [
                    f"Standing in studio scene {idx}-{j}, soft natural daylight, candid portrait"
                    for j in range(6)
                ]
            })

        out = rp.craft_prompts("Gere 30 imagens da Nerd Greta em cenarios variados", character="greta", kind="image", count=30, llm_call=llm, retry_delay=0.0)
        self.assertEqual(len(calls), 5)
        self.assertEqual(out["source"], "llm")
        self.assertEqual(len(out["image_prompts"]), 30)
        self.assertEqual(len(set(out["image_prompts"])), 30)
        # Subsequent chunks receive compact prior summaries so poses/settings stay varied
        self.assertNotIn("Already used poses/settings", calls[0][1]["content"])
        self.assertIn("Already used poses/settings", calls[1][1]["content"])
        self.assertIn("scene 0-0", calls[1][1]["content"])

    def test_100_item_chunking_no_30_cap(self):
        calls = []

        def llm(messages):
            idx = len(calls)
            calls.append(messages)
            m = __import__("re").search(r"Return exactly (\d+)", messages[0]["content"])
            k = int(m.group(1)) if m else 6
            return json.dumps({
                "image_prompts": [f"Editorial photo set {idx} pose {j}, natural window light" for j in range(k)]
            })

        out = rp.craft_prompts("Gere 100 imagens da Nerd Greta", character="greta", kind="image", count=100, llm_call=llm, retry_delay=0.0)
        self.assertEqual(len(calls), 17)  # 16 * 6 + 4
        self.assertEqual(len(out["image_prompts"]), 100)
        self.assertEqual(out["source"], "llm")

    def test_retry_recovers_from_transient_524(self):
        attempts = {"n": 0}

        def llm(messages):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("HTTP Error 524: <none>")
            return json.dumps({"image_prompts": ["Sitting by a library desk, warm daylight, candid shot"]})

        out = rp.craft_prompts("uma imagem na biblioteca", character="greta", kind="image", count=1, llm_call=llm, retries=2, retry_delay=0.0)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(out["source"], "llm")
        self.assertIn("library desk", out["image_prompts"][0])

    def test_persistent_524_on_one_chunk_falls_back_cleanly(self):
        chunk_calls = {"n": 0}

        def llm(messages):
            chunk_calls["n"] += 1
            if "sub-task #2" in messages[1]["content"]:
                raise RuntimeError("HTTP Error 524: <none>")
            return json.dumps({
                "image_prompts": [f"Library reading pose {i}, natural lighting, candid framing" for i in range(6)]
            })

        out = rp.craft_prompts("Gere 12 imagens da Nerd Greta na biblioteca", character="greta", kind="image", count=12, llm_call=llm, retries=1, retry_delay=0.0)
        self.assertEqual(len(out["image_prompts"]), 12)
        self.assertEqual(out["source"], "mixed")
        self.assertGreaterEqual(chunk_calls["n"], 3)  # chunk 1 (1 call) + chunk 2 (1 + 1 retry)

    def test_pipelined_image_batch_progress_shared_batch_and_single_zip(self):
        home = Path(tempfile.mkdtemp())
        gen_calls = []
        progress_events = []
        published = []

        orig_gen = rg.generate_images
        orig_pub = rg.publish_chat
        try:
            def fake_pub(h, agent, text, kind, key="", fields=None):
                published.append({"kind": kind, "key": key, "text": text, "fields": dict(fields or {})})
                if kind == "progress":
                    progress_events.append(dict(fields or {}))
                return {}

            def fake_gen(h, agent, prompts, **kw):
                gen_calls.append({"prompts": list(prompts), "batch_id": kw.get("batch_id"), "offset": kw.get("offset"), "total_count": kw.get("total_count"), "finalize_batch": kw.get("finalize_batch")})
                off = kw.get("offset", 0)
                paths = [f"/tmp/img_{off + i}.png" for i in range(len(prompts))]
                markers = [f"[[herdz-image:runpod/2026-12-20/img_{off + i}.png]]" for i in range(len(prompts))]
                return {"paths": paths, "batch": kw.get("batch_id"), "text": "\n".join(markers), "model_label": "Z-Image Turbo (RunPod)"}

            rg.generate_images = fake_gen
            rg.publish_chat = fake_pub
            ts = {
                "user_message": "Gere 14 imagens da Nerd Greta em diferentes cenarios",
                "history": [],
                "llm_call": lambda msgs: json.dumps({
                    "image_prompts": [f"Varied portrait scene {i}, soft natural light" for i in range(6)]
                }),
            }
            summary, markers = rc._run_pipelined_image_batch(home, "runpod-expert", ts, count=14, character="greta", opener=None, retry_delay=0.0)
        finally:
            rg.generate_images = orig_gen
            rg.publish_chat = orig_pub

        # 3 pipelined chunks: 6 + 6 + 2, all sharing the same batch_id and finalize_batch=False
        self.assertEqual([len(c["prompts"]) for c in gen_calls], [6, 6, 2])
        self.assertEqual([c["offset"] for c in gen_calls], [0, 6, 12])
        self.assertTrue(all(c["total_count"] == 14 and c["finalize_batch"] is False for c in gen_calls))
        batch_ids = {c["batch_id"] for c in gen_calls}
        self.assertEqual(len(batch_ids), 1)
        # Immediate planning progress emitted first, final done emitted last, exactly 1 zip published
        self.assertIn("planning batch 0/14", progress_events[0]["label"])
        self.assertEqual(progress_events[-1]["status"], "done")
        self.assertEqual(progress_events[-1]["done"], 14)
        self.assertEqual(progress_events[-1]["total"], 14)
        zip_cards = [p for p in published if p["kind"] == "batch"]
        self.assertEqual(len(zip_cards), 1)
        self.assertIn("[[herdz-zip:batch=", zip_cards[0]["text"])
        self.assertEqual(sum(1 for m in markers if m.startswith("[[herdz-image:")), 14)
        self.assertTrue(any(m.startswith("[[herdz-zip:") for m in markers))

    def test_pipelined_batch_cancel_stops_between_chunks(self):
        home = Path(tempfile.mkdtemp())
        gen_calls = []
        progress_events = []
        cancelled = {"flag": False}

        orig_gen = rg.generate_images
        orig_pub = rg.publish_chat
        try:
            rg.publish_chat = lambda h, agent, text, kind, key="", fields=None: (progress_events.append(dict(fields or {})) if kind == "progress" else None) or {}

            def fake_gen(h, agent, prompts, **kw):
                gen_calls.append(len(prompts))
                cancelled["flag"] = True  # operator clicks Stop right after chunk 1 completes
                paths = [f"/tmp/c_{i}.png" for i in range(len(prompts))]
                markers = [f"[[herdz-image:runpod/2026-12-20/c_{i}.png]]" for i in range(len(prompts))]
                return {"paths": paths, "batch": kw.get("batch_id"), "text": "\n".join(markers), "model_label": "Z-Image Turbo (RunPod)"}

            rg.generate_images = fake_gen
            ts = {
                "user_message": "Gere 18 imagens da Nerd Greta",
                "history": [],
                "llm_call": lambda msgs: json.dumps({"image_prompts": [f"Outdoor scene {i}, natural light" for i in range(6)]}),
                "is_cancelled": lambda: cancelled["flag"],
            }
            summary, markers = rc._run_pipelined_image_batch(home, "runpod-expert", ts, count=18, character="greta", opener=None, retry_delay=0.0)
        finally:
            rg.generate_images = orig_gen
            rg.publish_chat = orig_pub

        self.assertEqual(gen_calls, [6])  # chunks 2 and 3 never ran
        self.assertEqual(progress_events[-1]["status"], "stopped")
        self.assertEqual(progress_events[-1]["done"], 6)
        self.assertEqual(progress_events[-1]["total"], 18)
        self.assertIn("stopped by operator (6/18", summary)

    def test_complete_chat_fast_path_skips_monolithic_post_chat(self):
        home = Path(tempfile.mkdtemp())
        post_calls = []
        gen_chunks = []

        orig_post = rc._post_chat
        orig_gen = rg.generate_images
        orig_pub = rg.publish_chat
        orig_crafter = rc._llm_crafter
        try:
            rc._post_chat = lambda *a, **kw: post_calls.append(a) or {}
            rc._llm_crafter = lambda *a, **kw: (lambda msgs: json.dumps({"image_prompts": [f"Studio portrait {i}, daylight" for i in range(6)]}))
            rg.publish_chat = lambda *a, **kw: {}

            def fake_gen(h, agent, prompts, **kw):
                gen_chunks.append(len(prompts))
                off = kw.get("offset", 0)
                return {
                    "paths": [f"/tmp/p_{off + i}.png" for i in range(len(prompts))],
                    "batch": kw.get("batch_id"),
                    "text": "\n".join(f"[[herdz-image:runpod/x/p_{off + i}.png]]" for i in range(len(prompts))),
                    "model_label": "Z-Image Turbo (RunPod)",
                }

            rg.generate_images = fake_gen
            reply = rc.complete_chat(
                "https://example.invalid/v1",
                "qwen-obliterated",
                "Gere 30 imagens ultra-realistas da Nerd Greta em cenarios variados",
                opener=None,
                home=home,
                agent="runpod-expert",
                enable_tools=True,
            )
        finally:
            rc._post_chat = orig_post
            rg.generate_images = orig_gen
            rg.publish_chat = orig_pub
            rc._llm_crafter = orig_crafter

        self.assertEqual(post_calls, [])  # zero monolithic tool-call requests!
        self.assertEqual(gen_chunks, [6, 6, 6, 6, 6])
        self.assertIn("[[herdz-zip:batch=", reply)

    def test_pipelined_video_batch(self):
        home = Path(tempfile.mkdtemp())
        vid_calls = []
        progress_events = []

        orig_gvfp = rg.generate_video_from_prompt
        orig_pub = rg.publish_chat
        try:
            rg.publish_chat = lambda h, agent, text, kind, key="", fields=None: (progress_events.append(dict(fields or {})) if kind == "progress" else None) or {}

            def fake_gvfp(h, agent, img_p, mot_p="", **kw):
                idx = len(vid_calls) + 1
                vid_calls.append((img_p, mot_p))
                return {"ok": True, "stage": "video", "text": f"[[herdz-video:runpod/v_{idx}.mp4]]", "error": ""}

            rg.generate_video_from_prompt = fake_gvfp
            ts = {
                "user_message": "Gere 4 videos da Nerd Greta em cenarios diferentes",
                "history": [],
                "user_duration": 6.0,
                "llm_call": lambda msgs: json.dumps({
                    "video_prompts": [
                        {"image_prompt": f"Standing by window {i}, soft sunlight", "motion_prompt": f"Gentle camera pan {i}"}
                        for i in range(4)
                    ]
                }),
            }
            summary, markers = rc._run_pipelined_video_batch(home, "runpod-expert", ts, count=4, character="greta", opener=None, retry_delay=0.0)
        finally:
            rg.generate_video_from_prompt = orig_gvfp
            rg.publish_chat = orig_pub

        self.assertEqual(len(vid_calls), 4)
        self.assertEqual(len(markers), 4)
        self.assertEqual(progress_events[-1]["status"], "done")
        self.assertEqual(progress_events[-1]["done"], 4)
        self.assertEqual(progress_events[-1]["total"], 4)


class VramPhaseSplitTests(unittest.TestCase):
    """Two-phase batches: free ComfyUI VRAM, plan ALL prompt chunks with Qwen, then generate everything."""

    USER40 = ("Gere 40 imagens da Nerd Greta: 8 na biblioteca, 8 no banheiro, 8 selfies, 8 ao ar livre, 8 no quarto")

    def _run_images(self, count, *, llm=None, cancel_on=None, free_impl=None):
        home = Path(tempfile.mkdtemp())
        events = []  # ordered ("free"|"plan"|"gen", detail)
        progress = []
        state = {"cancel": False}
        orig_gen, orig_pub, orig_free = rg.generate_images, rg.publish_chat, rg.free_comfyui_vram
        try:
            rg.publish_chat = lambda h, agent, text, kind, key="", fields=None: (progress.append(dict(fields or {})) if kind == "progress" else None) or {}

            def fake_free(h, agent, **kw):
                events.append(("free", ""))
                return True

            rg.free_comfyui_vram = free_impl or fake_free

            def default_llm(msgs):
                events.append(("plan", msgs[1]["content"]))
                if cancel_on and cancel_on[0] == "plan" and sum(1 for e in events if e[0] == "plan") >= cancel_on[1]:
                    state["cancel"] = True
                return json.dumps({"image_prompts": [f"Distinct scene {len(events)}-{j}, natural light" for j in range(6)]})

            def fake_gen(h, agent, prompts, **kw):
                events.append(("gen", len(prompts)))
                if cancel_on and cancel_on[0] == "gen" and sum(1 for e in events if e[0] == "gen") >= cancel_on[1]:
                    state["cancel"] = True
                off = kw.get("offset", 0)
                return {
                    "paths": [f"/tmp/v_{off + i}.png" for i in range(len(prompts))],
                    "batch": kw.get("batch_id"),
                    "text": "\n".join(f"[[herdz-image:runpod/x/v_{off + i}.png]]" for i in range(len(prompts))),
                    "model_label": "Z-Image Turbo (RunPod)",
                }

            rg.generate_images = fake_gen
            ts = {"user_message": self.USER40, "history": [], "llm_call": llm or default_llm,
                  "is_cancelled": lambda: state["cancel"]}
            summary, markers = rc._run_pipelined_image_batch(home, "runpod-expert", ts, count=count, character="greta", opener=None, retry_delay=0.0)
        finally:
            rg.generate_images, rg.publish_chat, rg.free_comfyui_vram = orig_gen, orig_pub, orig_free
        return events, progress, summary, markers

    def test_free_vram_before_planning_and_all_plans_before_generation(self):
        events, progress, summary, markers = self._run_images(40)
        kinds = [e[0] for e in events]
        self.assertEqual(kinds[0], "free")
        self.assertEqual(kinds.count("plan"), 7)  # 6*6 + 4
        self.assertEqual(kinds.count("free"), 1)
        last_plan = max(i for i, k in enumerate(kinds) if k == "plan")
        first_gen = min(i for i, k in enumerate(kinds) if k == "gen")
        self.assertLess(last_plan, first_gen)
        self.assertEqual([e[1] for e in events if e[0] == "gen"], [6, 6, 6, 6, 6, 6, 4])
        labels = [p.get("label", "") for p in progress]
        self.assertTrue(any("planning prompts 7-12/40" in l for l in labels))
        self.assertTrue(any("planning prompts 37-40/40" in l for l in labels))
        self.assertEqual(sum(1 for m in markers if m.startswith("[[herdz-image:")), 40)
        self.assertEqual(sum(1 for m in markers if m.startswith("[[herdz-zip:")), 1)

    def test_chunk_range_passed_to_qwen(self):
        events, *_ = self._run_images(40)
        plans = [e[1] for e in events if e[0] == "plan"]
        self.assertIn("prompts 1 to 6 of 40", plans[0])
        self.assertIn("prompts 7 to 12 of 40", plans[1])
        self.assertIn("prompts 1-6", plans[1])
        self.assertIn("scenario breakdown", plans[1])
        self.assertIn("Already used poses/settings", plans[1])
        self.assertIn("prompts 37 to 40 of 40", plans[6])

    def test_free_vram_failure_never_blocks_batch(self):
        def boom(h, agent, **kw):
            raise OSError("comfy down")
        events, progress, summary, markers = self._run_images(12, free_impl=boom)
        self.assertEqual(sum(1 for m in markers if m.startswith("[[herdz-image:")), 12)

    def test_free_comfyui_vram_posts_free_and_swallows_errors(self):
        seen = {}

        class Resp:
            status = 200
            def read(self):
                return b""
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = json.loads(req.data.decode())
            seen["timeout"] = timeout
            return Resp()

        home = Path(tempfile.mkdtemp())
        self.assertTrue(rg.free_comfyui_vram(home, "runpod-expert", opener=opener, pod_id="abc123"))
        self.assertEqual(seen["url"], "https://abc123-8188.proxy.runpod.net/free")
        self.assertEqual(seen["body"], {"unload_models": True, "free_memory": True})
        self.assertLessEqual(seen["timeout"], 5)

        def bad(req, timeout=None):
            raise OSError("refused")
        self.assertFalse(rg.free_comfyui_vram(home, "runpod-expert", opener=bad, pod_id="abc123"))

    def test_cancel_during_phase1_planning_generates_nothing(self):
        events, progress, summary, markers = self._run_images(40, cancel_on=("plan", 2))
        self.assertEqual([e for e in events if e[0] == "gen"], [])
        self.assertLessEqual(sum(1 for e in events if e[0] == "plan"), 3)
        self.assertIn("stopped by operator (0/40", summary)
        self.assertEqual(progress[-1]["status"], "stopped")

    def test_cancel_during_phase2_generation_keeps_partial_and_zip(self):
        events, progress, summary, markers = self._run_images(40, cancel_on=("gen", 2))
        self.assertEqual([e[1] for e in events if e[0] == "gen"], [6, 6])
        self.assertIn("stopped by operator (12/40", summary)
        self.assertTrue(any(m.startswith("[[herdz-zip:") for m in markers))
        self.assertEqual(progress[-1]["status"], "stopped")

    def test_video_batch_plans_all_before_generating(self):
        home = Path(tempfile.mkdtemp())
        events = []
        orig_gvfp, orig_pub, orig_free = rg.generate_video_from_prompt, rg.publish_chat, rg.free_comfyui_vram
        try:
            rg.publish_chat = lambda *a, **kw: {}
            rg.free_comfyui_vram = lambda h, agent, **kw: events.append("free") or True

            def llm(msgs):
                events.append("plan")
                return json.dumps({"video_prompts": [
                    {"image_prompt": f"Scene {len(events)}-{i}, soft light", "motion_prompt": "slow pan"} for i in range(6)
                ]})

            def gvfp(h, agent, img, mot="", **kw):
                events.append("gen")
                return {"ok": True, "stage": "video", "text": f"[[herdz-video:runpod/v_{events.count('gen')}.mp4]]", "error": ""}

            rg.generate_video_from_prompt = gvfp
            ts = {"user_message": "Gere 14 videos da Nerd Greta", "history": [], "user_duration": 6.0, "llm_call": llm}
            summary, markers = rc._run_pipelined_video_batch(home, "runpod-expert", ts, count=14, character="greta", opener=None, retry_delay=0.0)
        finally:
            rg.generate_video_from_prompt, rg.publish_chat, rg.free_comfyui_vram = orig_gvfp, orig_pub, orig_free
        self.assertEqual(events[0], "free")
        self.assertLess(max(i for i, e in enumerate(events) if e == "plan"), min(i for i, e in enumerate(events) if e == "gen"))
        self.assertEqual(events.count("gen"), 14)
        self.assertEqual(len(markers), 14)

    def test_craft_timeout_is_bounded(self):
        self.assertLessEqual(rc.CRAFT_TIMEOUT_SECONDS, 90)
