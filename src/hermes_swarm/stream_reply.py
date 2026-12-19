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


def _pending_steer(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if not isinstance(value, list):
        return []
    rows: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            rows.append(item.strip())
        elif isinstance(item, dict):
            text = item.get("input") or item.get("message") or item.get("text") or ""
            if isinstance(text, str) and text.strip():
                rows.append(text.strip())
    return rows


_APPROVAL_EVENTS = {"approval.request", "approval.required", "exec.approval", "tool.approval"}
STALL_TIMEOUT_S = 600
STALL_TIMEOUT_MESSAGE = "Stopped — no progress for 10 min"
APPROVAL_DENIED_MESSAGE = "An approval in this run could not be shown, so it was denied."


def _event_run_id(payload: dict) -> str:
    for key in ("child_run_id", "approval_run_id", "run_id"):
        value = str(payload.get(key) or "").strip()
        if value and not any(char in value for char in "\r\n/ "):
            return value
    return ""


def _approval_source(name: str, payload: dict) -> dict | None:
    if name in _APPROVAL_EVENTS:
        return payload
    inner = payload.get("approval")
    if isinstance(inner, dict) and (inner.get("choices") or inner.get("command") or inner.get("description")):
        merged = dict(payload)
        merged.update(inner)
        return merged
    for key in ("data", "child"):
        nested = payload.get(key)
        if not isinstance(nested, dict):
            continue
        nested_name = str(nested.get("event") or nested.get("type") or "")
        if nested_name in _APPROVAL_EVENTS:
            return nested
    return None


def approval_undeliverable(payload: dict) -> bool:
    """True when the gateway tried to prompt and the API server cannot deliver it."""
    try:
        blob = json.dumps(payload, ensure_ascii=False).lower()
    except (TypeError, ValueError):
        return False
    return "not send()" in blob or "prompt send failed" in blob


def stall_expired(last_real: float, now: float, limit: float = STALL_TIMEOUT_S) -> bool:
    return now - last_real >= limit


def interpret_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize one SSE frame from chat completions or the runs API.

    Comment keepalives never reach this function. A blank data frame is ignored
    so it cannot reset a stall timer.
    """
    data = str(event.get("data") or "").strip()
    if not data or data.startswith(":"):
        return None
    if data == "[DONE]":
        return {"kind": "terminal", "status": "completed", "output": "", "error": ""}
    try:
        payload = json.loads(data) if data.startswith("{") or data.startswith("[") else None
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        return None
    sse_name = str(event.get("event") or "")
    body_name = str(payload.get("event") or payload.get("type") or "")
    name = body_name if sse_name in {"", "message"} and body_name else (sse_name or body_name)
    if approval_undeliverable(payload):
        return {
            "kind": "approval_blocked",
            "run_id": _event_run_id(payload),
            "detail": APPROVAL_DENIED_MESSAGE,
        }
    if name in {"tool.started", "tool.progress", "tool.completed", "tool.failed", "hermes.tool.progress", "tool.progress"}:
        phase = "started"
        if "failed" in name:
            phase = "failed"
        elif "completed" in name:
            phase = "completed"
        elif "progress" in name:
            phase = "progress"
        tool = str(payload.get("tool") or payload.get("tool_name") or payload.get("name") or "")
        try:
            duration = float(payload.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        return {
            "kind": "tool",
            "name": tool,
            "phase": phase,
            "preview": str(payload.get("preview") or payload.get("message") or "")[:240],
            "duration": duration,
            "error": bool(payload.get("error") or payload.get("is_error")),
            "child_run_id": _event_run_id(payload) if payload.get("child_run_id") or payload.get("approval_run_id") else "",
        }
    approval_payload = _approval_source(name, payload)
    if approval_payload is not None:
        payload = approval_payload
        name = "approval.request"
    if name == "approval.request":
        choices = payload.get("choices") if isinstance(payload.get("choices"), list) else ["once", "deny"]
        clean = [str(item).strip().lower() for item in choices if str(item).strip()]
        try:
            timeout = int(payload.get("timeout") or payload.get("timeout_seconds") or 300)
        except (TypeError, ValueError):
            timeout = 300
        command = str(payload.get("command") or payload.get("description") or payload.get("preview") or "").strip()
        tool = str(payload.get("tool") or payload.get("tool_name") or "")
        summary = command or tool or "This action needs approval."
        if tool and command and tool not in command:
            summary = f"{tool}: {command}"
        return {
            "kind": "approval",
            "run_id": _event_run_id(payload),
            "tool": tool,
            "summary": summary[:500],
            "choices": clean or ["once", "deny"],
            "timeout": max(30, min(timeout, 900)),
        }
    if name == "run.steered":
        text = payload.get("input") or payload.get("message") or payload.get("text") or ""
        return {"kind": "steered", "text": text if isinstance(text, str) else ""}
    if name in {"run.completed", "run.failed", "run.cancelled"}:
        return {
            "kind": "terminal",
            "status": name.split(".", 1)[1],
            "output": str(payload.get("output") or ""),
            "error": str(payload.get("error") or ""),
            "pending_steer": _pending_steer(payload.get("pending_steer")),
        }
    if name == "message.delta":
        text = payload.get("delta") or payload.get("text") or ""
        return {"kind": "text", "text": text if isinstance(text, str) else ""}
    if name == "reasoning.available":
        return {"kind": "status", "label": "Thinking"}
    if name in {"run.started", "message.started"}:
        return {"kind": "status", "label": "Thinking"}
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        delta = choices[0].get("delta") or {}
        if isinstance(delta, dict):
            text = delta.get("content")
            if isinstance(text, str) and text:
                return {"kind": "text", "text": text}
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                fn = tool_calls[0].get("function") if isinstance(tool_calls[0], dict) else None
                name = str((fn or {}).get("name") or "") if isinstance(fn, dict) else ""
                if name:
                    return {"kind": "tool", "name": name, "phase": "started", "preview": "", "duration": 0.0, "error": False}
    return None


def tool_status_label(name: str, elapsed: float) -> str:
    """The line under the bubble. Short calls say Calling; code says Running."""
    tool = (name or "tool").strip() or "tool"
    seconds = max(0.0, float(elapsed or 0))
    shown = f"{seconds:.1f}s" if seconds < 10 else f"{int(round(seconds))}s"
    readable = {
        "runpod_status": "Checking RunPod status…",
        "runpod_start": "Starting RunPod pod…",
        "runpod_stop": "Stopping RunPod pod…",
        "runpod_ssh_exec": "Running command on RunPod…",
        "runpod_generate_image": "Generating image on RunPod…",
        "runpod_generate_video": "Generating video on RunPod…",
        "terminal": "Running command…",
        "shell": "Running command…",
        "execute_code": "Running command…",
        "code_execution": "Running command…",
        "web_search": "Searching the web…",
        "search": "Searching the web…",
        "read_file": "Reading files…",
    }.get(tool)
    if readable:
        return f"{readable} · {shown}"
    specific = {
        "civitai_generate": "Sending prompt to Civitai",
        "civitai_batch": "Starting Civitai batch",
        "civitai_zip": "Building zip",
    }.get(tool)
    if specific:
        return f"{specific} · {shown}"
    verb = "Running" if tool.startswith("execute_") else "Calling"
    return f"{verb} {tool} · {shown}"


def stall_label(name: str, quiet: float) -> str:
    tool = (name or "the last step").strip() or "the last step"
    return f"No progress for {int(quiet)}s — waiting on {tool}"


def choice_label(choice: str) -> str:
    labels = {
        "once": "Allow once",
        "session": "Allow for this session",
        "always": "Always allow",
        "deny": "Deny",
        "approve": "Allow once",
    }
    key = (choice or "").strip().lower()
    if key in labels:
        return labels[key]
    return key.replace("_", " ").strip().capitalize() or "Choose"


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
