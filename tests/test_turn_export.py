from hermes_swarm.turn_export import extract_export_body, wants_export


def test_wants_md_export():
    assert wants_export("gera BUILD.md com as telas") == "md"


def test_extract_markdown_fence():
    reply = "Ok\n\n```markdown\n# Title\n\nBody here.\n```\n"
    body = extract_export_body(reply, "md")
    assert body.startswith("# Title")


def test_json_ignored_without_prompt():
    assert wants_export("liste os arquivos") is None