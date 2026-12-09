from pathlib import Path

from hermes_swarm.turn_export import (
    export_filename,
    looks_like_build_document,
    plan_slug,
    promote_study_build_export,
    save_turn_export,
    should_defer_ui_reverse_build_export,
)


def test_plan_slug_from_operator_goal():
    msg = "Objetivo: gerar o BUILD.md do painel da Search Atlas Product Data API"
    slug = plan_slug(msg)
    assert "search" in slug and "atlas" in slug


def test_export_filename_uses_plan_slug():
    name = export_filename(
        "BUILD.md para Search Atlas Product Data API",
        "md",
        "# BUILD.md\n\n| tela | note |\n|---|---|\n" + "| x | y |\n" * 40,
    )
    assert name.endswith("-BUILD.md")
    assert "search" in name.lower()


def test_narrative_chat_not_exported_as_build(tmp_path):
    reply = (
        "Confirmo a leitura das 78 capturas.\n\n"
        "Unsupported claims: o manifest QA só tem 001-024.\n"
        + ("detail " * 80)
    )
    row = save_turn_export(tmp_path, "ui-reverse", "gera BUILD.md com skill res", reply)
    assert row is None


def test_defer_export_when_zip_and_build_ask():
    assert should_defer_ui_reverse_build_export("ui-reverse", "use skill res e BUILD.md", has_study_images=True)
    assert not should_defer_ui_reverse_build_export("ui-reverse", "use skill res", has_study_images=False)


def test_looks_like_build_document():
    short = "# BUILD.md\n\nhello\n"
    assert not looks_like_build_document(short)
    long_build = "# BUILD.md\n\n| id | tela |\n|---|---|\n" + "| 1 | home |\n" * 80
    assert looks_like_build_document(long_build)


def test_promote_study_build_export(tmp_path):
    build = tmp_path / "ui-reverse" / "out" / "panel-latest" / "BUILD.md"
    build.parent.mkdir(parents=True)
    build.write_text("# BUILD.md\n\n| id | tela |\n|---|---|\n" + "| 1 | x |\n" * 90, encoding="utf-8")
    (tmp_path / "profiles" / "ui-reverse").mkdir(parents=True)
    (tmp_path / "state.db").write_bytes(b"")
    row = promote_study_build_export(
        tmp_path,
        "ui-reverse",
        "42",
        "BUILD.md Search Atlas Product Data API",
        build,
    )
    assert row and row["name"].endswith("-BUILD.md")
    assert (tmp_path / "attachments" / "panel-ui-reverse" / "outputs" / row["name"]).is_file()