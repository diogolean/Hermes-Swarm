"""Native profile settings stay in the Hermes files."""

from pathlib import Path

import pytest

from hermes_swarm.native_settings import NativeSettingsError, add_mcp, set_memory, set_skill, set_toolset, view


def test_settings_read_and_edit_the_profile_files(tmp_path: Path):
    profile = tmp_path / "profiles" / "general"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(
        "# keep this comment\nmemory:\n  memory_enabled: true\nagent:\n  disabled_toolsets:\n    - cronjob\n    - terminal\n",
        encoding="utf-8",
    )
    (profile / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
    skill = profile / "skills" / "notes"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# notes\n", encoding="utf-8")

    listed = view(tmp_path, "general")
    assert [(item["name"], item["enabled"]) for item in listed["skills"]] == [("notes", True)]
    assert "cronjob" in listed["toolsets"]["disabled"]

    set_skill(tmp_path, "general", "notes", False)
    assert (skill / "SKILL.md.disabled").is_file()
    with pytest.raises(NativeSettingsError, match="skill extra not found"):
        set_skill(tmp_path, "general", "extra", True)

    saved = set_toolset(tmp_path, "general", "cronjob", True)
    text = (profile / "config.yaml").read_text(encoding="utf-8")
    assert "# keep this comment" in text
    assert "cronjob" not in text
    assert "terminal" in text
    assert saved["cron"] == "ligado"
    remembered = set_memory(tmp_path, "general", False)
    assert remembered["memory_enabled"] is False
    assert "# keep this comment" in (profile / "config.yaml").read_text(encoding="utf-8")
    assert "memory_enabled: false" in (profile / "config.yaml").read_text(encoding="utf-8")

    add_mcp(tmp_path, "general", "docs", "https://example.test/mcp")
    assert "https://example.test/mcp" in (profile / "mcp.json").read_text(encoding="utf-8")
    with pytest.raises(NativeSettingsError):
        add_mcp(tmp_path, "general", "docs", "http://evil.test/mcp")
    with pytest.raises(NativeSettingsError):
        view(tmp_path, "../secrets")
