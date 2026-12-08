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
    assert skillui.get("enabled", True) is True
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


def test_register_links_all_three_from_real_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = Path(__file__).parents[1]
    (root / "skills" / "skillui" / "SKILL.md").write_text("# skillui\n", encoding="utf-8") if not (root / "skills" / "skillui" / "SKILL.md").is_file() else None

    def fake_git(repo: str, commit: str, destination: Path) -> None:
        if destination.name == "res":
            folder = destination / "skills/reverse-engineering-saas"
        elif destination.name == "frontend-design":
            folder = destination / "skills/frontend-design"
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
    monkeypatch.setattr(
        skills,
        "_skill_sha",
        lambda directory, _home: (EXPECTED.get(directory.name, EXPECTED["res"]), "https://github.com/example"),
    )
    home = tmp_path / "home"
    skills.sync_skills(home, root / "skills" / "manifest.yaml", root)
    npm_dir = home / "skills-cache/npm/skillui"
    npm_dir.mkdir(parents=True, exist_ok=True)
    (npm_dir / ".verified.json").write_text(
        '{"package":"skillui","version":"1.3.4","integrity":"sha512-test"}\n',
        encoding="utf-8",
    )
    binary = npm_dir / "node_modules/.bin/skillui"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    listed = skills.register_profile_skills(home, "ui-reverse", root / "skills" / "manifest.yaml", root)
    assert {row["name"] for row in listed} == {"frontend-design", "res", "skillui"}
    doctor = skills.doctor_rows(home, root / "skills" / "manifest.yaml", "ui-reverse")
    assert all(row["status"] == "installed" for row in doctor)
    for phrase, skill in (
        ("Use skill frontend-design.", "frontend-design"),
        ("usar skill skillui", "skillui"),
        ("Use a skill res.", "res"),
    ):
        assert skills.requested_skill_names(phrase) == [skill]
        context = skills.requested_skills_context(home, "ui-reverse", phrase)
        assert f"<enabled_skill name='{skill}'>" in context or f'<enabled_skill name="{skill}">' in context


def test_use_skill_res_with_trailing_period_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "checkout"
    (root / "skills").mkdir(parents=True)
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
        (folder / "SKILL.md").write_text("# res skill body\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    home = tmp_path / "home"
    skills.sync_skills(home, manifest, root)
    skills.register_profile_skills(home, "ui-reverse", manifest, root)
    names = skills.requested_skill_names("Use a skill res. Generate BUILD.md")
    assert names == ["res"]
    context = skills.requested_skills_context(home, "ui-reverse", "Use a skill res. Generate BUILD.md")
    assert "res skill body" in context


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
    with pytest.raises(skills.SkillNotFound, match='Skill "missing" is not installed'):
        skills.requested_skills_context(tmp_path, "ui-reverse", "use a skill missing")
    context = skills.requested_skills_context(tmp_path, "ui-reverse", "please reverse this panel")
    assert "# Real res" in context


def test_skills_doctor_prints_name_path_first_line_and_git_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    root = tmp_path / "checkout"
    (root / "skills").mkdir(parents=True)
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
        (folder / "SKILL.md").write_text("# reverse-engineering-saas\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    monkeypatch.setattr(skills, "_skill_sha", lambda _directory, _home: ("1111111111111111111111111111111111111111", "https://github.com/example/res"))
    home = tmp_path / "home"
    skills.sync_skills(home, manifest, root)
    from hermes_swarm.cli import main

    code = main(["skills", "doctor", "--home", str(home), "--root", str(root), "--manifest", str(manifest), "--profile", "ui-reverse"])
    captured = capsys.readouterr().out
    assert code == 0
    assert "name=res" in captured
    assert "profile=ui-reverse" in captured
    assert "first_line=\"# reverse-engineering-saas\"" in captured
    assert "git_rev_parse_HEAD=1111111111111111111111111111111111111111" in captured
    assert "path=" in captured


def test_sync_writes_manifest_snapshot_for_container_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "checkout"
    (root / "skills").mkdir(parents=True)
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
        (folder / "SKILL.md").write_text("# snap\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    home = tmp_path / "home"
    skills.sync_skills(home, manifest, root)
    snapshot = home / "skills-cache" / "manifest.snapshot.json"
    assert snapshot.is_file()
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert payload["skills"][0]["name"] == "res"


def test_container_doctor_script_matches_profile_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import subprocess as sp

    root = tmp_path / "checkout"
    (root / "skills").mkdir(parents=True)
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
        (folder / "SKILL.md").write_text("# reverse\n", encoding="utf-8")

    monkeypatch.setattr(skills, "_sync_git", fake_git)
    home = tmp_path / "home"
    skills.sync_skills(home, manifest, root)

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and any("rev-parse" in str(part) for part in cmd):
            return sp.CompletedProcess(cmd, 0, "1111111111111111111111111111111111111111\n", "")
        return sp.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(sp, "run", fake_run)
    script = Path(__file__).resolve().parents[1] / "scripts" / "skills-doctor-container.py"
    import importlib.util

    spec = importlib.util.spec_from_file_location("skills_doctor_container", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    code = module.main(["--home", str(home), "--profile", "ui-reverse"])
    assert code == 0


def test_skillui_rejects_input_outside_the_persistent_agent_trees(tmp_path: Path):
    outside = tmp_path.parent / "outside-ui"
    outside.mkdir(exist_ok=True)
    with pytest.raises(skills.SkillsError, match="under attachments or ui-reverse"):
        skills.run_skillui(tmp_path, outside)
