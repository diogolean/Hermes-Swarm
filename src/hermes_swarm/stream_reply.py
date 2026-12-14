"""Stream a gateway chat completion without showing raw DSML."""

from __future__ import annotations

import json
import re
from typing import Any, Callable

_BAR = r"(?:｜|\|)"
_OPEN = re.compile(rf"<\s*{_BAR}\s*{_BAR}?\s*DSML\s*{_BAR}\s*{_BAR}?\s*(?:tool_calls|calls)\s*>", re.IGNORECASE)
_CLOSE = re.compile(rf"<\s*/\s*{_BAR}\s*{_BAR}?\s*DSML\s*{_BAR}\s*{_BAR}?\s*(?:tool_calls|calls)\s*>", re.IGNORECASE)
_NAME = re.compile(r"""name\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _dsml_prefix(fragment: str) -> bool:
    """True while ``fragment`` might still grow into a DSML tool-call block."""
    if not fragment.startswith("<"):
        return False
    if _OPEN.match(fragment):
        return _CLOSE.search(fragment) is None
    if ">" in fragment:
        return False
    for suffix in ("tool_calls>", "calls>", "｜tool_calls>", "| tool_calls>", "|calls>"):
        if _OPEN.match(fragment + suffix):
            return True
    return bool(re.match(r"<\s*(?:｜|\|)?\s*(?:｜|\|)?\s*(?:D|DS|DSM|DSML)?\s*$", fragment, re.IGNORECASE))


class DsmlStream:
    """Hide tool-call markup as tokens arrive. A partial tag stays buffered."""

    def __init__(self) -> None:
        self._held = ""
        self.visible = ""
        self.tools: list[str] = []

    def push(self, delta: str) -> str:
        self._held += delta or ""
        self._drain()
        return self.visible

    def finish(self) -> str:
        if self._held and not (_OPEN.match(self._held) and _CLOSE.search(self._held) is None):
            if not _dsml_prefix(self._held):
                self.visible += self._held
        self._held = ""
        return self.visible

    def _drain(self) -> None:
        while self._held:
            start = self._held.find("<")
            if start < 0:
                self.visible += self._held
                self._held = ""
                return
            self.visible += self._held[:start]
            rest = self._held[start:]
            opener = _OPEN.match(rest)
            if opener:
                closer = _CLOSE.search(rest, opener.end())
                if closer is None:
                    self._held = rest
                    return
                block = rest[opener.start() : closer.end()]
                for name in _NAME.findall(block):
                    if name not in self.tools:
                        self.tools.append(name)
                self._held = rest[closer.end() :]
                continue
            if _dsml_prefix(rest):
                self._held = rest
                return
            self.visible += "<"
            self._held = rest[1:]


def parse_sse_events(buffer: str) -> tuple[list[dict[str, Any]], str]:
    """Split complete SSE events. Returns events and the unparsed tail."""
    events: list[dict[str, Any]] = []
    while "\n\n" in buffer:
        raw, buffer = buffer.split("\n\n", 1)
        if raw.startswith("\n"):
            raw = raw[1:]
        if not raw.strip() or raw.lstrip().startswith(":"):
            continue
        name = "message"
        data_lines: list[str] = []
        for line in raw.split("\n"):
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        data = "\n".join(data_lines).strip()
        events.append({"event": name, "data": data})
    return events, buffer


def deltas_from_event(event: dict[str, Any]) -> tuple[str, str]:
    """Return ``(text delta, tool name)`` from one SSE event. Either may be empty."""
    data = str(event.get("data") or "")
    if data == "[DONE]":
        return "", ""
    name = str(event.get("event") or "")
    try:
        payload = json.loads(data) if data.startswith("{") or data.startswith("[") else None
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        return "", ""
    tool = str(payload.get("tool_name") or payload.get("name") or "")
    if "tool" in name or payload.get("type") in {"hermes.tool.progress", "tool.progress"}:
        return "", tool
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        delta = choices[0].get("delta") or {}
        if isinstance(delta, dict):
            text = delta.get("content")
            if isinstance(text, str):
                return text, ""
    text = payload.get("content") or payload.get("text") or ""
    return (text if isinstance(text, str) else ""), tool


def relay_chunks(chunks: list[bytes], on_text: Callable[[str], None], on_tool: Callable[[str], None]) -> tuple[str, bool]:
    """Feed SSE bytes. Returns ``(raw content, streamed)``. ``streamed`` is false for a JSON body."""
    raw = b"".join(chunks)
    text = raw.decode("utf-8", "replace")
    stripped = text.lstrip()
    if stripped.startswith("{") and "data:" not in stripped[:40]:
        return text, False
    stream = DsmlStream()
    content: list[str] = []
    announced: set[str] = set()
    events, pending = parse_sse_events(text if text.endswith("\n\n") else text + "\n\n")
    for event in events:
        delta, tool = deltas_from_event(event)
        if tool and tool not in announced:
            announced.add(tool)
            stream.tools.append(tool)
            on_tool(tool)
        if delta:
            content.append(delta)
            on_text(stream.push(delta))
            for name in stream.tools:
                if name not in announced:
                    announced.add(name)
                    on_tool(name)
    stream.finish()
    return "".join(content), True
