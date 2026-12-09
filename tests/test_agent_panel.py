"""The right panel edits the Hermes cron file and does not return secrets."""

import json
from pathlib import Path

import pytest

from hermes_swarm.agent_panel import AgentPanelError, create_job, library_files, panel_view, update_job
from hermes_swarm.bot_agents import Agent


def test_cron_roundtrip_keeps_unknown_fields_and_hides_them(tmp_path: Path):
    created = create_job(tmp_path, "automation", "Manhã", "0 9 * * *", "Revise a fila")
    path = tmp_path / "profiles" / "automation" / "cron" / "jobs.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["jobs"][0]["deliver"] = "telegram"
    raw["jobs"][0]["origin"] = {"chat": "secret-chat"}
    raw["kept"] = True
    path.write_text(json.dumps(raw), encoding="utf-8")

    paused = update_job(tmp_path, "automation", created["id"], "pause")
    assert paused["enabled"] is False
    assert "deliver" not in paused
    assert "origin" not in paused
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["kept"] is True
    assert saved["jobs"][0]["deliver"] == "telegram"
    assert saved["jobs"][0]["origin"]["chat"] == "secret-chat"

    update_job(tmp_path, "automation", created["id"], "save", {"schedule": "30 8 * * 1", "prompt": "Novo texto", "name": "Manhã"})
    again = json.loads(path.read_text(encoding="utf-8"))
    assert again["jobs"][0]["schedule"]["expr"] == "30 8 * * 1"
    assert again["jobs"][0]["prompt"] == "Novo texto"
    assert again["jobs"][0]["deliver"] == "telegram"

    ran = update_job(tmp_path, "automation", created["id"], "run")
    assert ran["enabled"] is True
    assert ran["next_run_at"]

    with pytest.raises(AgentPanelError):
        update_job(tmp_path, "automation", created["id"], "delete", {"confirm": "errado"})
    update_job(tmp_path, "automation", created["id"], "delete", {"confirm": "Manhã"})
    assert json.loads(path.read_text(encoding="utf-8"))["jobs"] == []


def test_general_cron_lives_in_the_hermes_home(tmp_path: Path):
    create_job(tmp_path, "general", "Cadu", "15 10 * * *", "Olhe a fila")
    assert (tmp_path / "cron" / "jobs.json").is_file()
    assert not (tmp_path / "profiles" / "general" / "cron" / "jobs.json").exists()


def test_library_lists_only_this_agents_files(tmp_path: Path):
    own = tmp_path / "attachments" / "swarm-media"
    other = tmp_path / "attachments" / "swarm-research"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    (own / "shot.png").write_bytes(b"png")
    (own / "notes.txt").write_text("oi", encoding="utf-8")
    (other / "other.png").write_bytes(b"png")
    found = library_files(tmp_path, "media", "swarm-media")
    names = {item["name"] for item in found}
    assert names == {"shot.png", "notes.txt"}
    assert next(item for item in found if item["name"] == "shot.png")["kind"] == "media"
    assert next(item for item in found if item["name"] == "notes.txt")["kind"] == "file"
    assert Agent(id="media", name="Media", description="", instructions="").id == "media"


def test_panel_view_includes_profile_skills(tmp_path: Path):
    profile = tmp_path / "profiles" / "automation"
    skill = profile / "skills" / "webhook-contract"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Webhook contract\n", encoding="utf-8")
    shown = panel_view(
        tmp_path,
        Agent(id="automation", name="Automation", description="", instructions=""),
    )
    assert [(item["name"], item["enabled"]) for item in shown["skills"]] == [("webhook-contract", True)]
    assert shown["skills"][0]["path"].endswith("webhook-contract/SKILL.md")
