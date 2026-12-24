"""Server-sent chat tokens for the HERDZ panel.

JSON callers stay unchanged. The panel asks for text/event-stream and receives
delta events while the model is still writing, then one done event.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Iterator


OnDelta = Callable[[str], None]


def wants_stream(headers: Any, body: dict | None = None) -> bool:
    from hermes_swarm.prompt_budget import chat_streaming_enabled

    if not chat_streaming_enabled():
        return False
    payload = body or {}
    flag = payload.get("stream")
    if isinstance(flag, str):
        flag = flag.strip().lower() not in {"0", "false", "no", "off"}
    if flag is True:
        return True
    if flag is False:
        return False
    accept = ""
    if headers is not None:
        accept = str(headers.get("Accept") or headers.get("accept") or "")
    return "text/event-stream" in accept.lower()


def sse_pack(event: str, payload: dict) -> bytes:
    body = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {body}\n\n".encode("utf-8")


def iter_sse_payloads(raw: str) -> Iterator[dict]:
    for block in (raw or "").split("\n\n"):
        data_lines = []
        for line in block.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            continue
        data = "\n".join(data_lines).strip()
        if not data or data == "[DONE]":
            continue
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            yield parsed


def openai_delta_text(chunk: dict) -> str:
    choices = chunk.get("choices") if isinstance(chunk, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    delta = choices[0].get("delta") or {}
    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
        return delta["content"]
    message = choices[0].get("message") or {}
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    return ""


def gemini_delta_text(chunk: dict) -> str:
    candidates = chunk.get("candidates") if isinstance(chunk, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts") or [])
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "".join(texts)


def read_response_chunks(response, size: int = 256) -> Iterator[bytes]:
    read = getattr(response, "read", None)
    if not callable(read):
        return
    while True:
        try:
            chunk = read(size)
        except TypeError:
            data = read()
            if data:
                yield data if isinstance(data, bytes) else str(data).encode("utf-8")
            return
        if not chunk:
            return
        yield chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")


def collect_stream_text(
    chunks: Iterable[bytes],
    *,
    provider: str,
    on_delta: OnDelta | None = None,
    runtime: dict | None = None,
    model: str = "",
) -> str:
    buf = ""
    pieces: list[str] = []
    seen_model = model
    usage: dict[str, Any] = {}
    for chunk in chunks:
        buf += chunk.decode("utf-8", "replace")
        while "\n\n" in buf:
            block, buf = buf.split("\n\n", 1)
            for payload in iter_sse_payloads(block + "\n\n"):
                if isinstance(payload.get("model"), str) and payload.get("model"):
                    seen_model = str(payload["model"])
                if isinstance(payload.get("modelVersion"), str) and payload.get("modelVersion"):
                    seen_model = str(payload["modelVersion"])
                if isinstance(payload.get("usage"), dict):
                    usage = payload["usage"]
                if isinstance(payload.get("usageMetadata"), dict):
                    usage = payload["usageMetadata"]
                text = gemini_delta_text(payload) if provider == "gemini" else openai_delta_text(payload)
                if text:
                    pieces.append(text)
                    if on_delta is not None:
                        on_delta(text)
    leftover = buf.strip()
    if leftover.startswith("{") and not pieces:
        try:
            payload = json.loads(leftover)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            if provider == "gemini":
                text = gemini_delta_text(payload)
            else:
                text = openai_delta_text(payload)
                if not text:
                    choices = payload.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        message = choices[0].get("message") or {}
                        if isinstance(message, dict) and isinstance(message.get("content"), str):
                            text = message["content"]
            if text:
                pieces.append(text)
                if on_delta is not None:
                    on_delta(text)
            if isinstance(payload.get("usage"), dict):
                usage = payload["usage"]
    text = "".join(pieces).strip()
    if runtime is not None:
        runtime["provider"] = provider
        runtime["model"] = seen_model or model
        runtime["source"] = "stream"
        if provider == "gemini":
            runtime["prompt_tokens"] = str(int(usage.get("promptTokenCount") or 0))
            runtime["completion_tokens"] = str(int(usage.get("candidatesTokenCount") or 0))
        else:
            runtime["prompt_tokens"] = str(int(usage.get("prompt_tokens") or 0))
            runtime["completion_tokens"] = str(int(usage.get("completion_tokens") or 0))
    return text
