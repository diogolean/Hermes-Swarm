"""Detect and persist panel chat artifacts (BUILD.md, JSON, etc.)."""

from __future__ import annotations

import re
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


def export_filename(operator_message: str, ext: str, reply: str = "") -> str:
    low = (operator_message or "").lower()
    body = _strip_reply_meta(reply)
    if ext == "md" and ("build" in low or re.search(r"(?m)^#\s*BUILD\.md\b", body, flags=re.I)):
        return "BUILD.md"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"export-{stamp}.{ext}"


def save_turn_export(home: Path | None, agent_id: str, operator_message: str, reply: str) -> dict[str, str] | None:
    if home is None or not agent_id:
        return None
    ext = infer_export_ext(operator_message, reply)
    if not ext or not _EXPORT_EXT.fullmatch(ext):
        return None
    body = extract_export_body(reply, ext, operator_message=operator_message)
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