import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes_swarm import hermes_transcript as ht
from hermes_swarm.bot_agents import Agent


def make_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, created_source TEXT, thread_id TEXT, started_at REAL NOT NULL, message_count INTEGER DEFAULT 0, last_activity_at REAL, profile_name TEXT, title TEXT)")
    con.execute("create table messages (id integer primary key autoincrement, session_id text, role text, content text, timestamp real, active integer, platform_message_id text)")
    con.commit()
    con.close()


class PanelConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.agent = Agent(id="runpod-expert", name="RunPod", description="", instructions="")
        self.db = self.home / "profiles" / "runpod-expert" / "state.db"
        make_db(self.db)
        con = sqlite3.connect(self.db)
        con.execute("insert into sessions (id, source, started_at) values ('swarm-runpod-expert', 'telegram', 1)")
        con.execute("insert into messages (session_id, role, content, timestamp, active) values ('swarm-runpod-expert', 'user', 'old main message', 1, 1)")
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, session):
        con = sqlite3.connect(self.db)
        out = con.execute("select role, content from messages where session_id = ? and active = 1 order by id", (session,)).fetchall()
        con.close()
        return out

    def test_create_list_rename_delete(self):
        created = ht.create_panel_conversation(self.home, self.agent)
        self.assertTrue(created["ok"])
        self.assertEqual(created["title"], "New chat")
        self.assertTrue(created["id"].startswith("runpod-expert:swarm-chat-runpod-expert-"))
        sid = created["session_id"]
        con = sqlite3.connect(self.db)
        self.assertIsNotNone(con.execute("select 1 from sessions where id = ?", (sid,)).fetchone())
        con.close()
        rows = ht.merge_panel_conversations(self.home, "runpod-expert", ht.list_sessions(self.home, "runpod-expert", [self.agent]))
        ids = [r["id"] for r in rows]
        self.assertIn(created["id"], ids)
        mine = next(r for r in rows if r["id"] == created["id"])
        self.assertTrue(mine["managed"] and mine["deletable"])
        self.assertEqual(mine["message_count"], 0)
        # empty new chat is listed right after Main conversation
        main_idx = next(i for i, r in enumerate(rows) if r.get("canonical"))
        self.assertGreater(ids.index(created["id"]), main_idx)

        # messages go to the new chat only
        token = ht.set_panel_conversation("runpod-expert", sid)
        try:
            profile, target = ht.resolve_chat_target(self.home, self.agent)
            self.assertEqual(target, sid)
            self.assertEqual(ht.panel_api_session("runpod-expert"), "swarm-panel-" + sid)
            ht.append_user_message(self.db, target, "hello new chat", key="panel-user:abc")
            ht.append_turn(self.db, target, "hello new chat", "hi there", home=self.home, agent_id="runpod-expert", run_id="abc")
            ht.bind_thread(self.db, target, "runpod-expert", "1", "38")
        finally:
            ht.reset_panel_conversation(token)
        self.assertEqual(ht.resolve_chat_target(self.home, self.agent)[1], "swarm-runpod-expert")
        self.assertEqual(ht.panel_api_session("runpod-expert"), "swarm-panel-runpod-expert")
        self.assertEqual(self.rows("swarm-runpod-expert"), [("user", "old main message")])
        self.assertEqual([r[0] for r in self.rows(sid)], ["user", "assistant"])
        con = sqlite3.connect(self.db)
        self.assertIsNone(con.execute("select thread_id from sessions where id = ?", (sid,)).fetchone()[0])
        con.close()

        ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "hello new chat")
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "Hello new chat")
        renamed = ht.rename_panel_conversation(self.home, self.agent, created["id"], "Library set")
        self.assertEqual(renamed["title"], "Library set")
        ht.note_panel_conversation_message(self.home, "runpod-expert", sid, "another")
        self.assertEqual(ht.panel_conversations(self.home, "runpod-expert")[sid]["title"], "Library set")

        with self.assertRaises(ValueError):
            ht.delete_panel_conversation(self.home, self.agent, "runpod-expert:swarm-runpod-expert")
        with self.assertRaises(ValueError):
            ht.delete_panel_conversation(self.home, self.agent, "")
        # another agent cannot delete it
        other = Agent(id="civitai-expert", name="C", description="", instructions="")
        with self.assertRaises(ValueError):
            ht.delete_panel_conversation(self.home, other, created["id"])
        deleted = ht.delete_panel_conversation(self.home, self.agent, created["id"])
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.rows(sid), [])
        self.assertEqual(self.rows("swarm-runpod-expert"), [("user", "old main message")])
        rows = ht.merge_panel_conversations(self.home, "runpod-expert", ht.list_sessions(self.home, "runpod-expert", [self.agent]))
        self.assertNotIn(created["id"], [r["id"] for r in rows])

    def test_override_is_per_agent(self):
        token = ht.set_panel_conversation("runpod-expert", "swarm-chat-runpod-expert-abcdef")
        try:
            other = Agent(id="civitai-expert", name="C", description="", instructions="")
            self.assertNotEqual(ht.resolve_chat_target(self.home, other)[1], "swarm-chat-runpod-expert-abcdef")
        finally:
            ht.reset_panel_conversation(token)


class _FakeDirectory:
    def __init__(self, agent):
        self.agents = {agent.id: agent}


class FailureRecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.agent = Agent(id="runpod-expert", name="RunPod", description="", instructions="")
        self.db = self.home / "profiles" / "runpod-expert" / "state.db"
        make_db(self.db)
        con = sqlite3.connect(self.db)
        con.execute("insert into sessions (id, source, thread_id, started_at) values ('swarm-runpod-expert', 'telegram', '38', 1)")
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def handler(self):
        from hermes_swarm.bot_ui import BotHandler

        h = BotHandler.__new__(BotHandler)
        h.hermes_home = self.home
        h.directory = _FakeDirectory(self.agent)
        return h

    def messages(self, session="swarm-runpod-expert"):
        con = sqlite3.connect(self.db)
        out = con.execute("select role, content from messages where session_id = ? and active = 1 order by id", (session,)).fetchall()
        con.close()
        return out

    def test_timeout_records_error_and_finalizes_progress(self):
        h = self.handler()
        run = "981f9494b5624421b1aa671de02308e1"
        h._write_progress(run, "thinking", model="Qwen Obliterated")
        # runpod stores the user message early
        ht.append_user_message(self.db, "swarm-runpod-expert", "Generate images", key="panel-user:" + run)
        h._chat_fail_profile = "runpod-expert"
        h._chat_fail_progress = run
        h._chat_fail_message = "Generate images"
        h._record_chat_failure(ValueError("HTTP Error 524: <none>"))
        msgs = self.messages()
        self.assertEqual(msgs[0], ("user", "Generate images"))
        self.assertEqual(len(msgs), 2)
        self.assertTrue(msgs[1][1].startswith("Error: HTTP Error 524"))
        progress = json.loads((self.home / "swarm-bot" / "progress" / (run + ".json")).read_text())
        self.assertEqual(progress["phase"], "error")

    def test_error_stores_user_message_when_missing(self):
        h = self.handler()
        h._chat_fail_profile = "runpod-expert"
        h._chat_fail_progress = "abcdefabcdefabcdef"
        h._chat_fail_message = "hello"
        h._record_chat_failure(RuntimeError("connection reset"))
        self.assertEqual(self.messages(), [("user", "hello"), ("assistant", "Error: connection reset")])

    def test_error_goes_to_selected_conversation(self):
        created = ht.create_panel_conversation(self.home, self.agent)
        sid = created["session_id"]
        h = self.handler()
        token = ht.set_panel_conversation("runpod-expert", sid)
        try:
            h._chat_fail_profile = "runpod-expert"
            h._chat_fail_progress = "abcdefabcdefabcdee"
            h._chat_fail_message = "in new chat"
            h._record_chat_failure(RuntimeError("boom"))
        finally:
            ht.reset_panel_conversation(token)
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.messages(sid), [("user", "in new chat"), ("assistant", "Error: boom")])


if __name__ == "__main__":
    unittest.main()
