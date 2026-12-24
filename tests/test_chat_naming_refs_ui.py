import tempfile, time, unittest
from pathlib import Path
from unittest import mock

from hermes_swarm import hermes_transcript as ht
from hermes_swarm.bot_agents import Agent

WEB = Path(__file__).resolve().parents[1] / "web" / "swarm-bot"


class TitleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.agent = Agent(id="runpod-expert", name="RunPod", description="", instructions="")
        self.env = mock.patch.dict("os.environ", {"HERDZ_TITLE_LLM": "0"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_heuristic_is_short_and_clean(self):
        t = ht.heuristic_conversation_title("Quero uma imagem adulta dessa modelo, dela virada de costas, de calcinha")
        self.assertEqual(t, "Uma imagem adulta dessa modelo")
        self.assertLessEqual(len(t.split()), 6)
        self.assertEqual(ht.heuristic_conversation_title(""), "New chat")
        self.assertEqual(ht.heuristic_conversation_title("Gera com o Qwen: selfie de corpo inteiro na academia"), "Selfie de corpo inteiro na academia")

    def test_new_chat_auto_named_from_first_prompt(self):
        created = ht.create_panel_conversation(self.home, self.agent)
        sid = created["session_id"]
        ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "Quero uma imagem adulta dessa modelo, dela virada de costas")
        row = ht.panel_conversations(self.home, "runpod-expert")[sid]
        self.assertEqual(row["title"], "Uma imagem adulta dessa modelo")
        ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "outra coisa totalmente diferente aqui")
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "Uma imagem adulta dessa modelo")

    def test_llm_title_applied_unless_renamed(self):
        created = ht.create_panel_conversation(self.home, self.agent)
        sid = created["session_id"]
        ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "Quero uma imagem adulta dessa modelo")
        expected = ht.panel_conversations(self.home, "runpod-expert")[sid]["title"]
        self.assertTrue(ht.apply_llm_conversation_title(self.home, "runpod-expert", sid, expected, "Adult model photo"))
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "Adult model photo")
        ht.rename_panel_conversation(self.home, self.agent, created["id"], "My name")
        self.assertFalse(ht.apply_llm_conversation_title(self.home, "runpod-expert", sid, "Adult model photo", "Other"))
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "My name")

    def test_llm_failure_falls_back(self):
        with mock.patch.dict("os.environ", {"GROQ_API_KEY": ""}):
            with mock.patch.object(ht, "_title_llm_key", return_value=""):
                self.assertEqual(ht.llm_conversation_title(self.home, "hello world"), "")

    def test_llm_background_does_not_block(self):
        created = ht.create_panel_conversation(self.home, self.agent)
        sid = created["session_id"]
        def slow(home, message, **kw):
            time.sleep(2)
            return "Slow title"
        with mock.patch.dict("os.environ", {"HERDZ_TITLE_LLM": "1"}):
            with mock.patch.object(ht, "_title_llm_key", return_value="k"), mock.patch.object(ht, "llm_conversation_title", slow):
                t0 = time.time()
                ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "make a beach photo of the model")
                self.assertLess(time.time() - t0, 1.0)
                time.sleep(2.6)
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "Slow title")

    def test_main_conversation_title_and_rename(self):
        self.assertEqual(ht.main_conversation_title(self.home, self.agent), "")
        ht.note_main_conversation_message(self.home, self.agent, "Planeje a publicacao semanal do Ancient Knowledge no Pinterest")
        title = ht.main_conversation_title(self.home, self.agent)
        self.assertFalse(ht.is_generic_conversation_title(title))
        self.assertLessEqual(len(title.split()), 6)
        rows = ht.merge_panel_conversations(self.home, "runpod-expert", [{"id": "x", "agent": "runpod-expert", "canonical": True, "title": ""}])
        self.assertEqual(rows[0]["title"], title)
        renamed = ht.rename_panel_conversation(self.home, self.agent, "", "Ancient Knowledge")
        self.assertEqual(renamed["title"], "Ancient Knowledge")
        ht.note_main_conversation_message(self.home, self.agent, "something else entirely new")
        self.assertEqual(ht.main_conversation_title(self.home, self.agent), "Ancient Knowledge")
        # the @main row is never listed as a managed chat
        rows = ht.merge_panel_conversations(self.home, "runpod-expert", [])
        self.assertFalse(any(r.get("managed") for r in rows))
        with self.assertRaises(ValueError):
            ht.rename_panel_conversation(self.home, self.agent, "", "   ")


class UiTests(unittest.TestCase):
    def test_top_bar_label_and_inline_rename(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        css = (WEB / "app.css").read_text(encoding="utf-8")
        self.assertNotIn("Main conversation", html)
        self.assertNotIn('"Main conversation"', js)
        self.assertIn('id="conv-toggle"', html)
        self.assertIn("+ New chat", html)
        self.assertIn("function beginConvLabelRename", js)
        self.assertIn('event.key === "Escape"', js)
        self.assertIn('input.addEventListener("blur"', js)
        self.assertIn(".conv-label.is-editable", css)
        self.assertIn("CLOUD GPU ON", html + js)

    def test_refs_button_hidden_when_empty(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("isRunpodComposer() && savedRefsLoaded && savedRefsCache.length > 0", js)
        self.assertIn("data-save-ref", js)


if __name__ == "__main__":
    unittest.main()
