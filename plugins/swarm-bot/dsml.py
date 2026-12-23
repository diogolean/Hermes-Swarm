"""DeepSeek V4 DSML tool-call recovery for the Hermes gateway.

This file is the implementation. The panel loads this same file. The gateway
plugin loads it from this directory, because the panel package is not on the
container path.

Recovery runs only when the served model is DeepSeek, or when the response
does not name a model. A named non-DeepSeek model is left unchanged, even if
the text happens to contain the letters DSML.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

NOTICE = (
    "DeepSeek returned a tool call as text, so it was not executed. "
    "Restart the Hermes gateway so tool-call recovery can run the tool, then send the request again."
)

# Fullwidth bar U+FF5C, or the ASCII bars some logs show with spaces.
_BAR = r"(?:｜|\|)"
_TOKEN = rf"{_BAR}\s*{_BAR}?\s*DSML\s*{_BAR}\s*{_BAR}?"
_OPEN_BLOCK = re.compile(rf"<\s*{_TOKEN}\s*(?:tool_calls|calls)\s*>", re.IGNORECASE)
_CLOSE_BLOCK = re.compile(rf"<\s*/\s*{_TOKEN}\s*(?:tool_calls|calls)\s*>", re.IGNORECASE)
_INVOKE = re.compile(
    rf"<\s*{_TOKEN}\s*invoke\s+name\s*=\s*[\"']([^\"']+)[\"']\s*>(.*?)<\s*/\s*{_TOKEN}\s*invoke\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PARAM = re.compile(
    rf"<\s*{_TOKEN}\s*parameter\s+name\s*=\s*[\"']([^\"']+)[\"']\s+string\s*=\s*[\"'](true|false)[\"']\s*>(.*?)<\s*/\s*{_TOKEN}\s*parameter\s*>",
    re.IGNORECASE | re.DOTALL,
)
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-.]{0,80}$")


def contains_dsml(text: str) -> bool:
    return "DSML" in (text or "")


def recovers_model(model: str) -> bool:
    """True for DeepSeek and for a response that did not name its model."""
    folded = (model or "").strip().lower()
    if not folded:
        return True
    return "deepseek" in folded


def split_dsml(text: str) -> tuple[str, list[dict[str, str]]]:
    """Return ``(visible text, tool calls)``. Unclosed blocks are stripped, not executed."""
    raw = text or ""
    if not contains_dsml(raw):
        return raw, []
    calls: list[dict[str, str]] = []
    visible: list[str] = []
    cursor = 0
    for opener in _OPEN_BLOCK.finditer(raw):
        visible.append(raw[cursor : opener.start()])
        closer = _CLOSE_BLOCK.search(raw, opener.end())
        if closer is None:
            cursor = len(raw)
            break
        calls.extend(_invokes(raw[opener.end() : closer.start()]))
        cursor = closer.end()
    visible.append(raw[cursor:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(visible)).strip()
    return cleaned, calls


def preview_text(text: str) -> str:
    """One-line snippet. A tool-only DSML reply becomes ``Tool call``."""
    visible, calls = split_dsml(text or "")
    collapsed = " ".join(visible.split())
    if collapsed:
        return collapsed
    if calls or contains_dsml(text or ""):
        return "Tool call"
    return ""


def display_assistant_text(text: str) -> str:
    """Text safe to show. A tool-only DSML reply becomes a short notice."""
    visible, calls = split_dsml(text or "")
    if calls and not visible.strip():
        return NOTICE
    if contains_dsml(text or "") and not visible.strip():
        return NOTICE
    return visible


def install_transport_hook() -> bool:
    """Patch Hermes Chat Completions normalization. False when Hermes is not importable."""
    try:
        from agent.transports.chat_completions import ChatCompletionsTransport
        from agent.transports.types import ToolCall
    except Exception:
        return False
    current = ChatCompletionsTransport.normalize_response
    if getattr(current, "_herdz_dsml", False):
        return True

    def normalize_response(self, response, **kwargs):
        normalized = current(self, response, **kwargs)
        if not recovers_model(_response_model(response, kwargs)):
            return normalized
        return _apply_normalized(normalized, ToolCall)

    normalize_response._herdz_dsml = True  # type: ignore[attr-defined]
    ChatCompletionsTransport.normalize_response = normalize_response
    return True


def _response_model(response: Any, kwargs: dict) -> str:
    explicit = kwargs.get("model")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    served = getattr(response, "model", None)
    if isinstance(served, str) and served.strip():
        return served.strip()
    return ""


def _invokes(block: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for match in _INVOKE.finditer(block):
        name = match.group(1).strip()
        if not _NAME.fullmatch(name):
            continue
        arguments = _arguments(_PARAM.findall(match.group(2)))
        if arguments is None:
            continue
        found.append(
            {
                "id": _call_id(len(found), name, arguments),
                "name": name,
                "arguments": arguments,
            }
        )
    return found


def _arguments(params: list[tuple[str, str, str]]) -> str | None:
    if not params:
        return "{}"
    payload: dict[str, Any] = {}
    for name, is_string, value in params:
        key = name.strip()
        if not key or key in payload:
            return None
        if is_string.lower() == "true":
            payload[key] = value
            continue
        try:
            payload[key] = json.loads(value)
        except json.JSONDecodeError:
            return None
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _call_id(index: int, name: str, arguments: str) -> str:
    digest = hashlib.sha256(f"{index}:{name}:{arguments}".encode()).hexdigest()[:12]
    return f"call_dsml_{digest}"


def _apply_normalized(normalized: Any, tool_call_type: Any) -> Any:
    content = getattr(normalized, "content", None)
    existing = list(getattr(normalized, "tool_calls", None) or [])
    if not isinstance(content, str) or not contains_dsml(content):
        return normalized
    visible, recovered = split_dsml(content)
    if existing:
        return _replace(normalized, content=visible or None, tool_calls=existing, finish_reason=getattr(normalized, "finish_reason", None) or "tool_calls")
    if not recovered:
        return _replace(normalized, content=visible or None, tool_calls=existing or None, finish_reason=getattr(normalized, "finish_reason", None) or "stop")
    calls = []
    for item in recovered:
        try:
            calls.append(tool_call_type(id=item["id"], name=item["name"], arguments=item["arguments"]))
        except TypeError:
            calls.append(tool_call_type(id=item["id"], name=item["name"], arguments=item["arguments"], provider_data=None))
    return _replace(normalized, content=visible or None, tool_calls=calls, finish_reason="tool_calls")


def _replace(normalized: Any, *, content: str | None, tool_calls: Any, finish_reason: str | None) -> Any:
    import dataclasses

    if dataclasses.is_dataclass(normalized) and not isinstance(normalized, type):
        return dataclasses.replace(normalized, content=content, tool_calls=tool_calls, finish_reason=finish_reason or "stop")
    normalized.content = content
    normalized.tool_calls = tool_calls
    normalized.finish_reason = finish_reason or "stop"
    return normalized
