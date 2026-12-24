"""Hermes skill catalog, per-agent toggles, and the next-turn preamble."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import Agent
from hermes_swarm.bot_ui import AgentDirectory, answer_agent, gateway_reply, make_server
from hermes_swarm.hermes_skills import (
    catalog,
    chat_turn_is_live,
    compare_skill,
    config_path,
    ensure_defaults,
    read_lists,
    revert_change,
    set_enabled,
    track_chat_turn,
    turn_preamble,
)
from hermes_swarm.usage_store import record_event


ROOT_CONFIG = """
marker: keep-me
plugins:
  clone_timeout_seconds: 300
  enabled:
    - hermes-mobile-app-connector
    - ponytail
  disabled: []
model:
  provider: example
skills:
  creation_nudge_interval: 15
"""

PROFILE_CONFIG = """
marker: keep-me
plugins:
  enabled:
    - hermes-mobile-app-connector
  disabled: []
"""


def _skill(home: Path, category: str, name: str, description: str) -> None:
    folder = home / "skills" / category / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\nversion: 1.2.3\n---\n# {name}\nFollow this skill.\n",
        encoding="utf-8",
    )


def _plugin(home: Path, name: str) -> None:
    folder = home / "plugins" / name
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text(
        f"name: {name}\nversion: 5.3.3\ndescription: Lazy senior dev mode.\nauthor: Example\n",
        encoding="utf-8",
    )
    skill = folder / ".openclaw" / "skills" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# ponytail\nPrefer the smallest change.\n", encoding="utf-8")


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(ROOT_CONFIG, encoding="utf-8")
    for agent in ("developer", "ui-reverse", "research", "automation", "media"):
        profile = home / "profiles" / agent
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(PROFILE_CONFIG, encoding="utf-8")
        (profile / "SOUL.md").write_text(f"# {agent}\n", encoding="utf-8")
    captain = home / "profiles" / "captain-first-mate"
    captain.mkdir()
    (captain / "config.yaml").write_text("marker: captain-untouched\nplugins:\n  enabled: []\n", encoding="utf-8")
    (captain / "skills" / "secret-skill").mkdir(parents=True)
    (captain / "skills" / "secret-skill" / "SKILL.md").write_text("# captain only\n", encoding="utf-8")
    hidden = home / "skills" / "firstmate" / "hidden"
    hidden.mkdir(parents=True)
    (hidden / "SKILL.md").write_text("# do not read\n", encoding="utf-8")
    _plugin(home, "ponytail")
    _plugin(home, "swarm-bot")
    for name, description in (
        ("spec-driven-development", "Write the spec first."),
        ("addy-test-driven-development", "Red green refactor."),
        ("code-review-and-quality", "Review before merge."),
        ("graphify", "Read the code graph."),
        ("hermes-agent", "Operate Hermes."),
    ):
        _skill(home, "software-development" if name != "hermes-agent" else "autonomous-ai-agents", name, description)
    (home / ".local" / "share" / "graphify-venv").mkdir(parents=True)
    return home


def test_catalog_splits_native_and_installed_and_skips_captain(tmp_path: Path):
    home = _home(tmp_path)
    view = catalog(home, "developer")
    installed = {row["name"] for row in view["installed"]}
    native = {row["name"] for row in view["native"]}
    assert installed == {
        "ponytail",
        "spec-driven-development",
        "addy-test-driven-development",
        "code-review-and-quality",
        "graphify",
        "omniroute",
    }
    assert "hermes-agent" in native
    assert "swarm-bot" in native
    assert "hidden" not in native
    assert "secret-skill" not in native
    assert "secret-skill" not in installed
    graphify = next(row for row in view["installed"] if row["name"] == "graphify")
    assert "graphify-venv" in graphify["source"]
    assert graphify["path"].endswith("graphify/SKILL.md")
    assert graphify["version"] == "1.2.3"
    omni = next(row for row in view["installed"] if row["name"] == "omniroute")
    assert omni["enabled"] is False
    assert omni["wired"] is False
    assert omni["locked"] is True


def test_defaults_and_toggle_revert_round_trip(tmp_path: Path):
    home = _home(tmp_path)
    captain_before = (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes()
    ensure_defaults(home, who="diogo")
    assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before

    root = read_lists((home / "config.yaml").read_text(encoding="utf-8"))
    assert "ponytail" not in root["plugins.enabled"]
    assert "ponytail" in root["plugins.disabled"]
    assert "hermes-mobile-app-connector" in root["plugins.enabled"]
    assert "graphify" not in root["skills.disabled"]
    assert "spec-driven-development" in root["skills.disabled"]
    assert "keep-me" in (home / "config.yaml").read_text(encoding="utf-8")
    assert "creation_nudge_interval" in (home / "config.yaml").read_text(encoding="utf-8")

    developer = read_lists(config_path(home, "developer").read_text(encoding="utf-8"))
    assert "ponytail" in developer["plugins.enabled"]
    assert "ponytail" not in developer["plugins.disabled"]
    assert "spec-driven-development" not in developer["skills.disabled"]
    assert "graphify" not in developer["skills.disabled"]

    research = read_lists(config_path(home, "research").read_text(encoding="utf-8"))
    assert "ponytail" in research["plugins.disabled"]
    for name in ("spec-driven-development", "addy-test-driven-development", "code-review-and-quality", "graphify"):
        assert name in research["skills.disabled"]

    before_logs = len(catalog(home, "developer")["changelog"])
    ensure_defaults(home, who="diogo")
    assert len(catalog(home, "developer")["changelog"]) == before_logs

    saved = set_enabled(home, "developer", "plugin:ponytail", False, "diogo")
    assert saved["enabled"] is False
    assert saved["changes"][0]["before"] is True
    assert saved["changes"][0]["after"] is False
    assert saved["changes"][0]["who"] == "diogo"
    backups = list((home / "swarm-bot" / "config-backups" / "developer").glob("*-config.yaml"))
    assert backups
    assert "keep-me" in backups[-1].read_text(encoding="utf-8")
    off = turn_preamble(home, "developer")
    assert "plugin:ponytail" not in off
    assert "Prefer the smallest change" not in off
    assert "spec-driven-development" in off

    turned = set_enabled(home, "developer", "plugin:ponytail", True, "diogo")
    on = turn_preamble(home, "developer")
    assert "ponytail" in on
    assert "Prefer the smallest change" not in on
    assert "<enabled_skill name=\"ponytail\">" not in on
    assert "Full skill text loads only when the operator names that skill." in on

    revert_change(home, turned["changes"][0]["id"], "diogo")
    assert "ponytail" in read_lists(config_path(home, "developer").read_text(encoding="utf-8"))["plugins.disabled"]
    restored = turn_preamble(home, "developer")
    assert "Prefer the smallest change" not in restored

    try:
        set_enabled(home, "developer", "skill:hermes-agent", False, "diogo")
    except ValueError as exc:
        assert "hermes-agent" in str(exc)
    else:
        raise AssertionError("hermes-agent should stay on")
    try:
        set_enabled(home, "captain-first-mate", "plugin:ponytail", True, "diogo")
    except ValueError as exc:
        assert "captain" in str(exc).lower()
    else:
        raise AssertionError("captain profile must not be written")
    assert (home / "profiles" / "captain-first-mate" / "config.yaml").read_bytes() == captain_before


def test_next_turn_prompt_includes_the_enabled_skill(tmp_path: Path):
    home = _home(tmp_path)
    ensure_defaults(home, who="diogo")
    seen: dict[str, list] = {}

    def complete(model, messages):
        seen["messages"] = messages
        return {"text": "done", "model": model, "runtime": {"provider": "deepseek", "model": model, "source": "complete"}}

    directory = AgentDirectory(home / "agents.json", home / "sessions.json", hermes_home=home)
    agent = Agent(id="developer", name="Developer", description="", instructions="")
    answer_agent(
        directory,
        home,
        agent,
        "look at the repo",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=lambda *_args, **_kwargs: None,
        complete=complete,
    )
    prompt = seen["messages"][-1]["content"]
    assert "ponytail" in prompt
    assert "spec-driven-development" in prompt
    assert "Prefer the smallest change" not in prompt
    assert "<enabled_skill" not in prompt
    answer_agent(
        directory,
        home,
        agent,
        "Use skill spec-driven-development.",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=lambda *_args, **_kwargs: None,
        complete=complete,
    )
    assert "Write the spec first" in seen["messages"][-1]["content"]
    set_enabled(home, "developer", "skill:spec-driven-development", False, "diogo")
    answer_agent(
        directory,
        home,
        agent,
        "look again",
        api_base="http://127.0.0.1:9",
        api_key="",
        opener=lambda *_args, **_kwargs: None,
        complete=complete,
    )
    assert "Write the spec first" not in seen["messages"][-1]["content"]
    assert "spec-driven-development" not in seen["messages"][-1]["content"] or "Disabled" in seen["messages"][-1]["content"]
    assert chat_turn_is_live(home) == (False, "")


def test_compare_uses_the_skill_snapshot(tmp_path: Path):
    home = _home(tmp_path)
    record_event(
        home,
        {
            "agent": "developer",
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "duration_ms": 200,
            "retries": 1,
            "http_503": 1,
            "skills_snapshot": json.dumps(["plugin:ponytail", "skill:graphify"]),
        },
    )
    record_event(
        home,
        {
            "agent": "developer",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "duration_ms": 50,
            "retries": 0,
            "http_503": 0,
            "skills_snapshot": json.dumps(["skill:graphify"]),
        },
    )
    record_event(home, {"agent": "developer", "prompt_tokens": 999, "skills_snapshot": ""})
    report = compare_skill(home, "developer", "plugin:ponytail")
    assert report["with_skill"]["turns"] == 1
    assert report["with_skill"]["prompt_tokens"] == 100
    assert report["with_skill"]["http_503"] == 1
    assert report["without_skill"]["turns"] == 1
    assert report["without_skill"]["prompt_tokens"] == 10


def test_gateway_counts_503(tmp_path: Path):
    del tmp_path
    attempts = {"n": 0}

    class Response:
        def __init__(self):
            self._raw = b'{"choices":[{"message":{"content":"ok"}}],"model":"deepseek-flash"}'

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def opener(request, timeout=180):
        del request, timeout
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError("http://gateway", 503, "unavailable", None, io.BytesIO(b"{}"))
        return Response()

    text, failure, runtime = gateway_reply(urllib.request.Request("http://gateway"), opener, "")
    assert text == "ok"
    assert failure == ""
    assert runtime["http_503"] == "1"
    assert runtime["retries"] == "1"


def test_chat_turn_blocks_restart(tmp_path: Path):
    home = _home(tmp_path)
    from hermes_swarm.study_activity import deploy_should_skip_bot_restart

    with track_chat_turn(home, "developer"):
        skip, note = deploy_should_skip_bot_restart(home)
        assert skip is True
        assert "developer" in note
    skip, _note = deploy_should_skip_bot_restart(home)
    assert skip is False


def test_panel_requires_login_and_serves_the_skills_tab(tmp_path: Path):
    home = _home(tmp_path)
    directory = AgentDirectory(home / "agents.json", home / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "panel-key", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/", timeout=5) as response:
            page = response.read().decode()
        assert 'id="open-skills"' in page
        assert 'id="skills-page"' in page
        assert 'data-info="skills"' in page
        try:
            urllib.request.urlopen(base + "/api/hermes-skills", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("skills catalog must require a session")
        login = urllib.request.Request(
            base + "/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        def call(path: str, payload: dict | None = None) -> dict:
            request = urllib.request.Request(
                base + path,
                data=None if payload is None else json.dumps(payload).encode(),
                method="GET" if payload is None else "POST",
                headers={"Cookie": cookie},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.loads(response.read().decode())

        listed = call("/api/hermes-skills?agent=developer")
        assert any(row["name"] == "ponytail" and row["enabled"] for row in listed["installed"])
        saved = call("/api/hermes-skills", {"agent": "developer", "id": "plugin:ponytail", "enabled": False})
        assert saved["enabled"] is False
        preview = call("/api/hermes-skills/preview?agent=developer")
        assert "Prefer the smallest change" not in preview["preamble"]
        turned = call("/api/hermes-skills", {"agent": "developer", "id": "plugin:ponytail", "enabled": True})
        preview = call("/api/hermes-skills/preview?agent=developer")
        assert "ponytail" in preview["preamble"]
        assert "Prefer the smallest change" not in preview["preamble"]
        call("/api/hermes-skills", {"revert": turned["changes"][0]["id"]})
        preview = call("/api/hermes-skills/preview?agent=developer")
        assert "Prefer the smallest change" not in preview["preamble"]
        log = call("/api/hermes-skills?agent=developer")["changelog"]
        assert log[0]["action"] == "revert"
        assert log[0]["who"] == "diogo"
        assert log[0]["skill"] == "plugin:ponytail"
    finally:
        server.shutdown()
