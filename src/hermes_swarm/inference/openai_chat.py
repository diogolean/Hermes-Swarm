"""OpenAI-compatible chat client.

DeepSeek, and the declared OpenRouter and Together endpoints, speak this
protocol. The client sends one request. It does not retry a timeout or a
429. The API key is placed only in the Authorization header and is removed
from any error text.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

from hermes_swarm.inference.errors import (
    AuthenticationError,
    InferenceError,
    ProviderTimeout,
    ProviderUnavailable,
    RateLimitError,
)
from hermes_swarm.inference.usage import Completion, Usage, usage_from_payload


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


class UrllibTransport:
    """Stdlib HTTP. The caller supplies headers and must not log them."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return HttpResponse(response.status, response.read())
        except urllib.error.HTTPError as exc:
            return HttpResponse(exc.code, exc.read())
        except (TimeoutError, socket.timeout) as exc:
            raise ProviderTimeout("the provider timed out") from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise ProviderTimeout("the provider timed out") from exc
            raise ProviderUnavailable("the provider connection failed") from exc


class OpenAIChatClient:
    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        api_key: str,
        transport: Any | None = None,
        timeout: float = 60,
        auth_scheme: str = "Bearer",
        cost_for: Any | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise InferenceError(f"{provider} API key is empty")
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._transport = transport or UrllibTransport()
        self._timeout = timeout
        self._auth_scheme = auth_scheme
        self._cost_for = cost_for

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        max_tokens: int | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> Completion:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if extra_body:
            payload.update(extra_body)
        started = time.perf_counter()
        response = self._post(payload)
        elapsed = int((time.perf_counter() - started) * 1000)
        if stream:
            completion = _from_sse(self.provider, model, response.body)
        else:
            completion = _from_json(self.provider, model, response.body)
        cost, basis = self._price(model, completion.usage)
        return Completion(
            provider=completion.provider,
            model=completion.model or model,
            content=completion.content,
            finish_reason=completion.finish_reason,
            tool_calls=completion.tool_calls,
            usage=completion.usage,
            latency_ms=elapsed,
            estimated_cost_usd=cost,
            cost_basis=basis,
            raw=completion.raw,
        )

    def _post(self, payload: dict[str, Any]) -> HttpResponse:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"{self._auth_scheme} {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if payload.get("stream") else "application/json",
        }
        try:
            response = self._transport.request(
                "POST",
                f"{self.base_url}/chat/completions",
                headers,
                body,
                self._timeout,
            )
        except (ProviderTimeout, ProviderUnavailable):
            raise
        except OSError as exc:
            raise ProviderUnavailable("the provider connection failed") from exc
        self._raise_for_status(response)
        return response

    def _raise_for_status(self, response: HttpResponse) -> None:
        if 200 <= response.status < 300:
            return
        if response.status in (401, 403):
            raise AuthenticationError(
                f"{self.provider} rejected the API key (HTTP {response.status}). The key was not logged."
            )
        if response.status == 429:
            raise RateLimitError(
                f"{self.provider} returned HTTP 429. The client does not retry."
            )
        if response.status >= 500:
            raise ProviderUnavailable(f"{self.provider} returned HTTP {response.status}")
        detail = _safe_body(response.body, self._api_key)
        raise InferenceError(f"{self.provider} returned HTTP {response.status}: {detail}")

    def _price(self, model: str, usage: Usage) -> tuple[str | None, str]:
        if self._cost_for is None:
            return None, "this provider has no verified price table"
        return self._cost_for(model, usage)


def _from_json(provider: str, model: str, body: bytes) -> Completion:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InferenceError(f"{provider} returned a body that is not JSON") from exc
    if not isinstance(payload, dict):
        raise InferenceError(f"{provider} returned a JSON value that is not an object")
    choices = payload.get("choices") or []
    message: dict[str, Any] = {}
    finish = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        raw_message = choices[0].get("message") or {}
        if isinstance(raw_message, dict):
            message = raw_message
        finish = str(choices[0].get("finish_reason") or "")
    content = message.get("content")
    tool_calls = message.get("tool_calls") or []
    return Completion(
        provider=provider,
        model=str(payload.get("model") or model),
        content=content if isinstance(content, str) else "",
        finish_reason=finish,
        tool_calls=tuple(call for call in tool_calls if isinstance(call, dict)),
        usage=usage_from_payload(payload.get("usage") if isinstance(payload.get("usage"), dict) else None),
        raw={key: value for key, value in payload.items() if key != "choices"},
    )


def _from_sse(provider: str, model: str, body: bytes) -> Completion:
    text_parts: list[str] = []
    tool_parts: dict[int, dict[str, Any]] = {}
    finish = ""
    usage = Usage()
    seen_model = model
    for event in body.decode("utf-8", "replace").split("\n\n"):
        for line in event.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if not data or data == "[DONE]":
                continue
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError as exc:
                raise InferenceError(f"{provider} returned a stream chunk that is not JSON") from exc
            if not isinstance(chunk, dict):
                continue
            if isinstance(chunk.get("model"), str):
                seen_model = chunk["model"]
            if isinstance(chunk.get("usage"), dict):
                usage = usage_from_payload(chunk["usage"])
            choices = chunk.get("choices") or []
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish = str(choice["finish_reason"])
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            if isinstance(delta.get("content"), str):
                text_parts.append(delta["content"])
            for call in delta.get("tool_calls") or []:
                if isinstance(call, dict):
                    _merge_tool_delta(tool_parts, call)
    ordered = tuple(tool_parts[index] for index in sorted(tool_parts))
    return Completion(
        provider=provider,
        model=seen_model,
        content="".join(text_parts),
        finish_reason=finish,
        tool_calls=ordered,
        usage=usage,
    )


def _merge_tool_delta(parts: dict[int, dict[str, Any]], call: dict[str, Any]) -> None:
    index = call.get("index")
    if not isinstance(index, int):
        index = 0
    current = parts.setdefault(
        index,
        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
    )
    if isinstance(call.get("id"), str) and call["id"]:
        current["id"] = call["id"]
    if isinstance(call.get("type"), str) and call["type"]:
        current["type"] = call["type"]
    function = call.get("function") or {}
    if not isinstance(function, dict):
        return
    target = current["function"]
    if isinstance(function.get("name"), str):
        target["name"] += function["name"]
    if isinstance(function.get("arguments"), str):
        target["arguments"] += function["arguments"]


def _safe_body(body: bytes, secret: str) -> str:
    text = body.decode("utf-8", "replace").strip().replace("\n", " ")
    if secret:
        text = text.replace(secret, "[redacted]")
    if len(text) > 300:
        text = text[:300] + "..."
    return text or "empty body"
