"""Validate a Hermes or OpenAI-shaped response before accepting it.

Technical transport failures are a separate class from malformed tool calls
and incomplete answers. By default only the latter escalate to the strong
slot. Hermes' own fallback chain remains the place for rate-limit and
connection retries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Validation:
    ok: bool
    kind: str
    detail: str

    def as_dict(self) -> dict[str, str | bool]:
        return {"ok": self.ok, "kind": self.kind, "detail": self.detail}


def _ok() -> Validation:
    return Validation(True, "ok", "")


def _fail(kind: str, detail: str) -> Validation:
    return Validation(False, kind, detail)


def _message(payload: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Return ``(content, finish_reason, tool_calls)`` from a loose payload."""
    if "choices" in payload:
        choices = payload.get("choices") or []
        if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
            return None, None, None
        choice = choices[0]
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        return (
            message.get("content"),
            choice.get("finish_reason"),
            message.get("tool_calls"),
        )
    return payload.get("content"), payload.get("finish_reason"), payload.get("tool_calls")


def _tool_calls_ok(tool_calls: Any) -> Validation | None:
    if tool_calls is None:
        return None
    if not isinstance(tool_calls, list) or not tool_calls:
        return _fail("tool_call", "tool_calls is not a non-empty list")
    for index, call in enumerate(tool_calls):
        if not isinstance(call, dict):
            return _fail("tool_call", f"tool call {index} is not an object")
        function = call.get("function") or {}
        if not isinstance(function, dict):
            return _fail("tool_call", f"tool call {index} has no function object")
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            return _fail("tool_call", f"tool call {index} is missing a function name")
        arguments = function.get("arguments", "{}")
        if isinstance(arguments, dict):
            continue
        if not isinstance(arguments, str):
            return _fail("tool_call", f"tool call {index} arguments are not a string or object")
        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return _fail("tool_call", f"tool call {index} arguments are not valid JSON")
        if not isinstance(parsed, dict):
            return _fail("tool_call", f"tool call {index} arguments must be a JSON object")
    return None


def validate_response(
    payload: dict[str, Any],
    *,
    expect_json: bool = False,
    treat_length_as_incomplete: bool = True,
) -> Validation:
    if not isinstance(payload, dict):
        return _fail("technical", "response is not an object")

    error = payload.get("error")
    if isinstance(error, dict) and error:
        message = str(error.get("message") or error.get("code") or "provider error")
        return _fail("technical", message)
    status = payload.get("status_code")
    if isinstance(status, int) and status >= 500:
        return _fail("technical", f"HTTP {status}")

    content, finish, tool_calls = _message(payload)
    finish_reason = str(finish or "")
    if finish_reason == "error":
        return _fail("technical", "finish_reason is error")

    tool_problem = _tool_calls_ok(tool_calls)
    if tool_problem is not None:
        return tool_problem

    has_tools = isinstance(tool_calls, list) and bool(tool_calls)
    text = content if isinstance(content, str) else ""
    if not text.strip() and not has_tools:
        return _fail("incomplete", "response has no content and no tool calls")

    if treat_length_as_incomplete and finish_reason == "length":
        return _fail("incomplete", "finish_reason is length")

    if expect_json and not has_tools:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return _fail("structured", "expected JSON content")
        if not isinstance(parsed, (dict, list)):
            return _fail("structured", "JSON content must be an object or array")
    return _ok()
