"""Pinned skills are real files, never prompt-only declarations."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hermes_swarm import skills


EXPECTED = {
    "res": "1d05d9c4a9f96d3cd94e9fa49609f98d7e4b4563",
    "skillui": "d49998afcbc98260da88da91a5282352ad64a983",
    "frontend-design": "c82f95bc9d46711013adb11f692bcd915f559ce0",
}


def test_repository_manifest_pins_the_three_expected_commits():
    root = Path(__file__).parents[1]
    rows = skills.load_manifest(root / "skills" / "manifest.yaml")
    assert {row["name"]: row["commit"] for row in rows} == EXPECTED
    skillui = next(row for row in rows if row["name"] == "skillui")
    assert skillui["npm"]["version"] == "1.3.4"
    assert skillui["npm"]["integrity"].startswith("sha512-")
    assert (root / skillui["skill_path"] / "SKILL.md").is_file()


def test_sync_is_idempotent_and_registers_all_three_for_ui_reverse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "skills" / "skillui").mkdir(parents=True)
    (root / "skills" / "skillui" / "SKILL.md").write_text("---\nname: skillui\ndescription: wrapper\n---\n", encoding="utf-8")
    manifest = root / "skills" / "manifest.yaml"
    manifest.write_text(
        """
version: 1
skills:
  - {name: res, repo: "https://github.com/example/res", commit: "1111111111111111111111111111111111111111", skill_path: "skills/res", profiles: [ui-reverse]}
  - {name: frontend-design, repo: "https://github.com/example/design", commit: "2222222222222222222222222222222222222222", skill_path: "skills/frontend-design", profiles: [ui-reverse]}
  - name: skillui
    repo: "https://github.com/example/skillui"
    commit: "3333333333333333333333333333333333333333"
    skill_path: "skills/skillui"
    source: local-wrapper
    profiles: [ui-reverse]
    npm: {package: skillui, version: "1.3.4", integrity: "sha512-test"}
""",
        encoding="utf-8",
    )

    def fake_git(_repo: str, _commit: str, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        if destination.name == "res":
            folder = destination / "skills" / "res"
        elif destination.name == "frontend-design":
            folder = destination / "skills" / "frontend-design"
        else:
            return
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(f"# {destination.name}\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    monkeypatch.setattr(
        skills,
        "_sync_npm",
        lambda _destination, spec: {"package": spec["package"], "version": spec["version"], "integrity": spec["integrity"]},
    )
    home = tmp_path / "home"
    first = skills.sync_skills(home, manifest, root)
    second = skills.sync_skills(home, manifest, root)
    assert [row["name"] for row in first] == ["res", "frontend-design", "skillui"]
    assert second == first
    registered = skills.discover_skills(home, "ui-reverse")
    assert {row["name"] for row in registered} == {"res", "frontend-design", "skillui"}
    assert all(row["installed"] and row["enabled"] for row in registered)
    links = list((home / "profiles" / "ui-reverse" / "skills").iterdir())
    assert len(links) == 3
    assert all(path.is_symlink() for path in links)
    for link in links:
        target = link.readlink()
        assert not target.is_absolute()
        assert (link.parent / target / "SKILL.md").is_file()
    state = json.loads((home / "skills-cache" / "registry.json").read_text(encoding="utf-8"))
    assert len(state["skills"]) == 3


def test_relative_skill_symlinks_resolve_under_container_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "skills" / "skillui").mkdir(parents=True)
    (root / "skills" / "skillui" / "SKILL.md").write_text("# skillui\n", encoding="utf-8")
    manifest = root / "skills" / "manifest.yaml"
    manifest.write_text(
        """
version: 1
skills:
  - {name: res, repo: "https://github.com/example/res", commit: "1111111111111111111111111111111111111111", skill_path: "skills/res", profiles: [ui-reverse]}
""",
        encoding="utf-8",
    )

    def fake_git(_repo: str, _commit: str, destination: Path) -> None:
        folder = destination / "skills" / "res"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("# res\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    host = tmp_path / "srv-hermes"
    skills.sync_skills(host, manifest, root)
    container = tmp_path / "opt-data"
    shutil.copytree(host, container, symlinks=True)
    link = container / "profiles/ui-reverse/skills/res"
    assert link.is_symlink()
    assert (link / "SKILL.md").read_text(encoding="utf-8") == "# res\n"
    inspected = skills._inspect_skill_link(container, "ui-reverse", "res")
    assert inspected["error"] == ""
    assert inspected["target"].startswith("../")
    assert skills.load_skill(container, "ui-reverse", "res").startswith("# res")


def test_named_skill_loads_real_file_and_missing_skill_is_clear(tmp_path: Path):
    folder = tmp_path / "profiles" / "ui-reverse" / "skills" / "res"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("# Real res\n", encoding="utf-8")
    assert skills.requested_skill_names("Please use the skill res for this analysis.") == ["res"]
    assert skills.requested_skill_names("use a skill res") == ["res"]
    assert skills.load_skill(tmp_path, "ui-reverse", "res") == "# Real res\n"
    context = skills.requested_skills_context(tmp_path, "ui-reverse", "use a skill res")
    assert "# Real res" in context
    with pytest.raises(skills.SkillNotFound, match="skill missing não encontrada"):
        skills.requested_skills_context(tmp_path, "ui-reverse", "use a skill missing")


def test_skillui_rejects_input_outside_the_persistent_agent_trees(tmp_path: Path):
    outside = tmp_path.parent / "outside-ui"
    outside.mkdir(exist_ok=True)
    with pytest.raises(skills.SkillsError, match="under attachments or ui-reverse"):
        skills.run_skillui(tmp_path, outside)
