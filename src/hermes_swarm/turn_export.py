"""Detect and persist panel chat artifacts (BUILD.md, JSON, etc.)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import quote

_EXPORT_EXT = re.compile(r"^(md|json|csv|txt)$")
_FENCE = re.compile(r"```(?:[\w-]+)?\s*\n([\s\S]*?)```", re.MULTILINE)


def wants_export(operator_message: str) -> str | None:
    low = (operator_message or "").lower()
    if re.search(r"\b(build\.md|\.md\b|markdown|arquivo\s+md|gera(r|)\s+.*\.md)\b", low):
        return "md"
    if re.search(r"(\.json\b|arquivo\s+json|json\s+file|export.*json)", low):
        return "json"
    if re.search(r"(\.csv\b|arquivo\s+csv)", low):
        return "csv"
    return None


def _strip_reply_meta(reply: str) -> str:
    text = (reply or "").strip()
    text = re.sub(r"\n---\s*Model for this turn:[\s\S]*$", "", text, flags=re.I).strip()
    text = re.sub(r"\nModel for this turn:\s*.+$", "", text, flags=re.M | re.I).strip()
    text = re.sub(r"\n---\s*lido por Gemini[\s\S]*$", "", text, flags=re.I).strip()
    return text


def extract_export_body(reply: str, ext: str) -> str:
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
        for block in blocks:
            if block.startswith("#") or len(block) > 120:
                return block
        if text.startswith("#") and len(text) > 80:
            return text
        return ""
    if blocks:
        return blocks[0]
    return text if len(text) > 40 else ""


def export_filename(operator_message: str, ext: str) -> str:
    low = (operator_message or "").lower()
    if ext == "md" and "build" in low:
        return "BUILD.md"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"export-{stamp}.{ext}"


def save_turn_export(home: Path | None, agent_id: str, operator_message: str, reply: str) -> dict[str, str] | None:
    if home is None or not agent_id:
        return None
    ext = wants_export(operator_message)
    if not ext or not _EXPORT_EXT.fullmatch(ext):
        return None
    body = extract_export_body(reply, ext)
    if len(body) < 40:
        return None
    name = export_filename(operator_message, ext)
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