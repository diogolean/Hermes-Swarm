"""Detect and persist panel chat artifacts (BUILD.md, JSON, etc.)."""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from urllib.parse import quote

_EXPORT_EXT = re.compile(r"^(md|json|csv|txt)$")
_FENCE = re.compile(r"```(?:[\w-]+)?\s*\n([\s\S]*?)```", re.MULTILINE)
_MD_WANTS = re.compile(
    r"\b("
    r"build\.md|\.md\b|markdown|arquivo\s+md|md\s+file|"
    r"download\s+\S*\.md|gera(?:r)?\s+\S*\.md|"
    r"(?:write|produce|output|create|save|export)\s+\S*\.md|"
    r"engenharia\s+reversa|skill\s+res|use\s+skill\s+res"
    r")\b",
    re.I,
)
_HEADING_START = re.compile(r"(?m)^#{1,6}\s+\S")


def wants_export(operator_message: str) -> str | None:
    low = (operator_message or "").lower()
    if _MD_WANTS.search(low):
        return "md"
    if re.search(r"(\.json\b|arquivo\s+json|json\s+file|export.*json)", low):
        return "json"
    if re.search(r"(\.csv\b|arquivo\s+csv)", low):
        return "csv"
    return None


def infer_export_ext(operator_message: str, reply: str) -> str | None:
    chosen = wants_export(operator_message)
    if chosen:
        return chosen
    text = _strip_reply_meta(reply)
    if re.search(r"(?m)^#\s*BUILD\.md\b", text, flags=re.I):
        return "md"
    if text.startswith("#") and len(text) > 400 and re.search(r"\bBUILD\b", text[:400], flags=re.I):
        return "md"
    if text.startswith("#") and len(text) > 1200:
        return "md"
    trimmed = text.strip()
    if trimmed.startswith("{") or trimmed.startswith("["):
        return "json"
    return None


def _strip_reply_meta(reply: str) -> str:
    text = (reply or "").strip()
    text = re.sub(r"\n---\s*Model for this turn:[\s\S]*$", "", text, flags=re.I).strip()
    text = re.sub(r"\nModel for this turn:\s*.+$", "", text, flags=re.M | re.I).strip()
    text = re.sub(r"\n---\s*lido por Gemini[\s\S]*$", "", text, flags=re.I).strip()
    return text


def _markdown_from_reply(text: str, *, requested: bool) -> str:
    blocks = [match.group(1).strip() for match in _FENCE.finditer(text)]
    md_blocks = [block for block in blocks if block.startswith("#") or len(block) > 120]
    if md_blocks:
        return max(md_blocks, key=len)
    heading = _HEADING_START.search(text)
    if heading:
        chunk = text[heading.start() :].strip()
        if len(chunk) >= 40:
            return chunk
    if text.startswith("#") and len(text) >= 40:
        return text
    if requested and len(text) >= 40:
        return text
    return ""


def extract_export_body(reply: str, ext: str, *, operator_message: str = "") -> str:
    if ext not in {"md", "json", "csv", "txt"}:
        return ""
    text = _strip_reply_meta(reply)
    blocks = [match.group(1).strip() for match in _FENCE.finditer(text)]
    if ext == "json":
        for block in blocks:
            if block.startswith("{") or block.startswith("["):
                return block
        trimmed = text.strip()
        if trimmed.startswith("{") or trimmed.startswith("["):
            return trimmed
        return ""
    if ext == "md":
        return _markdown_from_reply(text, requested=wants_export(operator_message) == "md")
    if blocks:
        return blocks[0]
    return text if len(text) > 40 else ""


def plan_slug(operator_message: str) -> str:
    """Short filesystem-safe label from the operator goal (product / panel name)."""
    text = (operator_message or "").strip()
    for pattern in (
        r"(?i)painel\s+(?:da\s+|de\s+|do\s+)?([A-Za-z0-9][^\n,.]{6,100})",
        r"(?i)especifica[cç][aã]o\s+funcional[^.:\n]*[:\s]+([^\n.]{8,120})",
        r"(?i)BUILD\.md\s+(?:do\s+painel\s+(?:da\s+|de\s+)?)?([^\n.]{8,120})",
        r"(?i)search\s+atlas[^\n.]{0,80}",
    ):
        match = re.search(pattern, text)
        if not match:
            continue
        text = match.group(1) if match.lastindex else match.group(0)
        break
    words = re.findall(r"[a-z0-9]{3,}", text.lower())
    slug = "-".join(words[:8])[:72].strip("-")
    return slug or "panel"


def export_filename(operator_message: str, ext: str, reply: str = "") -> str:
    body = _strip_reply_meta(reply)
    low = (operator_message or "").lower()
    is_build = ext == "md" and (
        "build" in low
        or re.search(r"(?m)^#\s*BUILD\.md\b", body, flags=re.I)
        or re.search(r"(?m)^#\s+BUILD\b", body, flags=re.I)
    )
    if is_build:
        slug = plan_slug(operator_message)
        return f"{slug}-BUILD.md"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"export-{stamp}.{ext}"


def looks_like_build_document(body: str) -> bool:
    text = (body or "").strip()
    if len(text) < 800:
        return False
    if re.search(r"(?m)^#\s*BUILD\.md\b", text, flags=re.I):
        return True
    if re.search(r"(?m)^#\s+BUILD\b", text, flags=re.I) and len(text) >= 1200:
        return True
    if re.search(r"\|\s*(?:tela|screen|id)\s*\|", text, flags=re.I) and len(text) >= 1000:
        return True
    if text.count("|") >= 12 and re.search(r"(?m)^#{1,3}\s+", text) and len(text) >= 1500:
        return True
    return False


def should_defer_ui_reverse_build_export(agent_id: str, operator_message: str, *, has_study_images: bool) -> bool:
    if agent_id != "ui-reverse" or not has_study_images:
        return False
    return wants_export(operator_message) == "md"


def promote_study_build_export(
    home: Path | None,
    agent_id: str,
    message_id: str,
    operator_message: str,
    build_path: Path,
) -> dict[str, str] | None:
    """Attach panel-latest BUILD.md to the chat turn that triggered the study."""
    if home is None or not agent_id or not message_id or not build_path.is_file():
        return None
    body = build_path.read_text(encoding="utf-8")
    if len(body.strip()) < 80:
        return None
    name = export_filename(operator_message, "md", body)
    folder = home / "attachments" / f"panel-{agent_id}" / "outputs"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if target.exists():
        target = folder / f"{target.stem}-{int(time.time())}{target.suffix}"
        name = target.name
    shutil.copyfile(build_path, target)
    relative = target.relative_to(home / "attachments").as_posix()
    export_row = {
        "name": name,
        "path": relative,
        "url": f"/api/agent-panel/file?agent={quote(agent_id)}&path={quote(relative, safe='')}",
        "kind": "md",
    }
    from hermes_swarm.hermes_transcript import save_panel_export_link

    save_panel_export_link(home, agent_id, message_id, export_row)
    return export_row


def save_turn_export(
    home: Path | None,
    agent_id: str,
    operator_message: str,
    reply: str,
    *,
    skip: bool = False,
) -> dict[str, str] | None:
    if home is None or not agent_id or skip:
        return None
    ext = infer_export_ext(operator_message, reply)
    if not ext or not _EXPORT_EXT.fullmatch(ext):
        return None
    body = extract_export_body(reply, ext, operator_message=operator_message)
    if ext == "md" and wants_export(operator_message) == "md" and not looks_like_build_document(body):
        return None
    if len(body) < 40:
        return None
    name = export_filename(operator_message, ext, reply)
    folder = home / "attachments" / f"panel-{agent_id}" / "outputs"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if target.exists():
        stem = target.stem
        target = folder / f"{stem}-{int(time.time())}{target.suffix}"
        name = target.name
    target.write_text(body, encoding="utf-8")
    relative = target.relative_to(home / "attachments").as_posix()
    return {
        "name": name,
        "path": relative,
        "url": f"/api/agent-panel/file?agent={quote(agent_id)}&path={quote(relative, safe='')}",
        "kind": ext,
    }