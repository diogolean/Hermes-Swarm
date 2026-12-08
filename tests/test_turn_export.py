from hermes_swarm.turn_export import extract_export_body, infer_export_ext, wants_export


def test_wants_md_export():
    assert wants_export("gera BUILD.md com as telas") == "md"


def test_extract_markdown_fence():
    reply = "Ok\n\n```markdown\n# Title\n\nBody here.\n```\n"
    body = extract_export_body(reply, "md")
    assert body.startswith("# Title")


def test_json_ignored_without_prompt():
    assert wants_export("liste os arquivos") is None


def test_infer_md_from_build_reply():
    reply = "# BUILD.md — Example\n\n| id | note |\n|---|---|\n| 1 | x |\n" + ("detail " * 120)
    assert infer_export_ext("use skill res", reply) == "md"