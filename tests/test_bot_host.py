"""Host effects for agent profiles and forum topics. No network."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_host import ensure_forum_topic, rewrite_config_routes, write_profile


def test_write_profile_and_routes(tmp_path: Path):
    agent = Agent(id="field-notes", name="Field Notes", description="ledger", instructions="Cite sources.")
    write_profile(tmp_path, agent)
    config = (tmp_path / "profiles" / "field-notes" / "config.yaml").read_text(encoding="utf-8")
    assert "provider: deepseek" in config
    assert "default: deepseek-flash" in config
    assert (tmp_path / "profiles" / "field-notes" / "distribution.yaml").is_file()
    route_file = tmp_path / "config.yaml"
    route_file.write_text("gateway:\n  profile_routes: []\n", encoding="utf-8")
    rewrite_config_routes(
        route_file,
        [{"name": "general", "platform": "telegram", "profile": "general", "chat_id": "-100", "thread_id": "1"}],
    )
    text = route_file.read_text(encoding="utf-8")
    assert "hermes-swarm-topics: begin" in text
    assert "field-notes" not in text


class _Body:
    def __init__(self, payload: dict):
        self.payload = payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_topic_create_uses_the_agent_name(tmp_path: Path):
    del tmp_path
    seen: dict[str, str] = {}

    def opener(request, timeout=30):
        del timeout
        seen["method"] = request.full_url.rsplit("/", 1)[-1]
        seen["body"] = request.data.decode()
        return _Body({"ok": True, "result": {"message_thread_id": 21}})

    agent = Agent(id="field-notes", name="Field Notes", description="ledger", instructions="Cite sources.")
    thread_id = ensure_forum_topic(agent, token="topic-token", chat_id="-100200", opener=opener)
    assert thread_id == "21"
    assert seen["method"] == "createForumTopic"
    assert "Field Notes" in seen["body"]
    assert "topic-token" not in seen["body"]
