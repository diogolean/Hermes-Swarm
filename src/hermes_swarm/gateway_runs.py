"""Panel chat through the Hermes runs API.

Chat completions cannot deliver an approval prompt: the gateway logs
'API server uses HTTP request/response, not send()' and then waits.
POST /v1/runs plus GET /v1/runs/{id}/events carries tool, approval, and
completion events. POST /v1/runs/{id}/approval answers them.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

from hermes_swarm.bot_ui import profile_api_root
from hermes_swarm.redact import redact
from hermes_swarm.stream_reply import (
    STALL_TIMEOUT_MESSAGE,
    STALL_TIMEOUT_S,
    DsmlStream,
    interpret_event,
    parse_sse_events,
    stall_expired,
)

_RUNS_FALLBACK = frozenset({404, 405, 501})


def answer_run(api_base: str, api_key: str, profile: str, run_id: str, choice: str, opener) -> bool:
    """POST a choice to a run. The key is not logged."""
    if not run_id or any(char in run_id for char in "\r\n/ ") or choice not in {"once", "session", "always", "deny"}:
        return False
    root = profile_api_root(api_base, profile)
    request = urllib.request.Request(
        f"{root}/v1/runs/{run_id}/approval",
        data=json.dumps({"choice": choice}).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=20) as response:
            response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        print(f"gateway approval status={exc.code}", file=sys.stderr)
        return False
    except Exception:
        print("gateway approval status=error", file=sys.stderr)
        return False
    return status < 400


def stream_run(
    api_base: str,
    api_key: str,
    profile: str,
    model: str,
    provider: str,
    messages: list[dict],
    opener,
    sink,
    *,
    session_id: str = "",
    stall_after: float = STALL_TIMEOUT_S,
    approval_policy=None,
) -> tuple[str, str, dict[str, str]] | None:
    """Run one turn. None means this gateway has no runs API, so the caller should fall back."""
    history: list[dict[str, str]] = []
    user = ""
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = item.get("content")
        if not isinstance(content, str) or role not in {"user", "assistant", "system"}:
            continue
        if role == "user":
            if user:
                _remember_history(history, "user", user)
            user = content
            continue
        if user:
            _remember_history(history, "user", user)
            user = ""
        _remember_history(history, role, content)
    if not user:
        return None
    root = profile_api_root(api_base, profile)
    body: dict = {"input": user, "model": model, "conversation_history": history[-40:]}
    if provider:
        body["provider"] = provider
    if session_id:
        body["session_id"] = session_id
    request = urllib.request.Request(
        f"{root}/v1/runs",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=30) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        if exc.code in _RUNS_FALLBACK:
            return None
        return _runs_http_failure(exc.code, _error_body(exc), api_key, provider, model)
    except Exception:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if status in _RUNS_FALLBACK:
        return None
    if status >= 400:
        return _runs_http_failure(status, raw, api_key, provider, model)
    try:
        started = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return None
    run_id = str(started.get("run_id") or "") if isinstance(started, dict) else ""
    if not run_id or any(char in run_id for char in "\r\n/ "):
        return None
    sink({"kind": "status", "label": "Thinking", "run_id": run_id})
    events = urllib.request.Request(
        f"{root}/v1/runs/{run_id}/events",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"},
        method="GET",
    )
    return _read_events(
        events,
        opener,
        api_key,
        sink,
        provider,
        model,
        run_id,
        api_base=api_base,
        profile=profile,
        stall_after=stall_after,
        approval_policy=approval_policy,
    )


def _remember_history(history: list[dict[str, str]], role: str, content: str) -> None:
    """Keep one copy of a steered user line. A repeated user line is the replay."""
    text = content.strip()
    if not text:
        return
    if role == "user" and any(item.get("role") == "user" and item.get("content") == text for item in history):
        return
    history.append({"role": role, "content": text})


def steer_run(api_base: str, api_key: str, profile: str, run_id: str, text: str, opener) -> bool:
    """POST the gateway steer endpoint. True when the run accepted the text."""
    if not run_id or any(char in run_id for char in "\r\n/ ") or not text.strip():
        return False
    root = profile_api_root(api_base, profile)
    request = urllib.request.Request(
        f"{root}/v1/runs/{run_id}/steer",
        data=json.dumps({"input": text}).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=20) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        print(f"gateway steer status={exc.code}", file=sys.stderr)
        return False
    except Exception:
        print("gateway steer status=error", file=sys.stderr)
        return False
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if api_key and api_key in raw:
        raw = raw.replace(api_key, "")
    if status == 409 or status >= 400:
        print(f"gateway steer status={status}", file=sys.stderr)
        return False
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError:
        payload = {}
    if isinstance(payload, dict) and payload.get("accepted") is False:
        return False
    return True


def fetch_run(api_base: str, api_key: str, profile: str, run_id: str, opener) -> dict:
    """Read one run. An empty dict means the status could not be read. The key is not logged."""
    if not run_id or any(char in run_id for char in "\r\n/ "):
        return {}
    root = profile_api_root(api_base, profile)
    request = urllib.request.Request(
        f"{root}/v1/runs/{run_id}",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with opener(request, timeout=15) as response:
            raw = response.read()
    except Exception:
        print("gateway run status=error", file=sys.stderr)
        return {}
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if api_key and api_key in raw:
        raw = raw.replace(api_key, "")
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


_FINAL_RUN_STATES = {"completed", "succeeded", "success", "complete"}
_ENDED_RUN_STATES = _FINAL_RUN_STATES | {"failed", "error", "cancelled", "canceled", "stopped", "interrupted", "timeout", "timed_out"}


def _completed_output(api_base: str, api_key: str, profile: str, run_id: str, opener, *, wait_s: float = 20.0) -> str:
    """Full final output of a run whose event stream closed without run.completed ("" if unavailable)."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        payload = fetch_run(api_base, api_key, profile, run_id, opener)
        status = str(payload.get("status") or "").strip().lower()
        output = str(payload.get("output") or "").strip()
        if status in _FINAL_RUN_STATES and output:
            return output
        if status in _ENDED_RUN_STATES:
            return ""
        if time.monotonic() >= deadline:
            return ""
        time.sleep(0.5)


def run_end_label(payload: dict | None) -> str:
    """Final status line after a stream closes without a terminal event."""
    body = payload if isinstance(payload, dict) else {}
    status = str(body.get("status") or "").strip().lower()
    error = str(body.get("error") or body.get("message") or "").strip()
    if status in {"completed", "succeeded", "success", "complete"}:
        return ""
    if status in {"cancelled", "canceled", "stopped"}:
        return "Stopped"
    if status in {"timeout", "timed_out"}:
        return STALL_TIMEOUT_MESSAGE
    if status in {"failed", "error"}:
        reason = error or "the run failed"
        return reason if reason.startswith("Failed:") else f"Failed: {reason}"[:220]
    return "Interrupted"


def stop_run(api_base: str, api_key: str, profile: str, run_id: str, opener) -> None:
    """Ask the gateway to stop a run. Failures stay quiet and never include the key."""
    if not run_id or any(char in run_id for char in "\r\n/ "):
        return
    root = profile_api_root(api_base, profile)
    request = urllib.request.Request(
        f"{root}/v1/runs/{run_id}/stop",
        data=b"{}",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=20) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        print(f"gateway stop status={exc.code}", file=sys.stderr)
    except Exception:
        print("gateway stop status=error", file=sys.stderr)


def _error_body(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read()
    except Exception:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


def _runs_http_failure(status: int, raw: str, api_key: str, provider: str, model: str) -> tuple[str, str, dict[str, str]]:
    """Surface a runs error. Chat completions is only for 404, 405, and 501."""
    cleaned = redact(raw or "", extra=[api_key] if api_key else [])
    code = ""
    short = " ".join(cleaned.split())
    try:
        payload = json.loads(cleaned) if cleaned else {}
    except json.JSONDecodeError:
        payload = {}
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "")
            short = str(error.get("message") or short)
        elif isinstance(error, str):
            code = error if " " not in error else ""
            short = str(payload.get("message") or error)
        elif payload.get("message"):
            code = str(payload.get("code") or "")
            short = str(payload.get("message"))
    short = " ".join(str(short or "").split())[:180]
    if code and short and short != code:
        message = f"Gateway {status} {code}: {short}"
    elif code:
        message = f"Gateway {status} {code}"
    elif short:
        message = f"Gateway {status}: {short}"
    else:
        message = f"Gateway {status}"
    print(f"gateway runs error {message}", file=sys.stderr)
    return "", message, {
        "provider": provider,
        "model": model,
        "source": "runs",
        "http_status": str(status),
        "stop_fallback": "1",
    }


def _read_events(
    request,
    opener,
    api_key: str,
    sink,
    provider: str,
    model: str,
    run_id: str,
    *,
    api_base: str = "",
    profile: str = "",
    stall_after: float = STALL_TIMEOUT_S,
    approval_policy=None,
) -> tuple[str, str, dict[str, str]]:
    runtime = {"provider": provider, "model": model, "source": "runs", "run_id": run_id}
    stream = DsmlStream()
    output = ""
    failure = ""
    last_tool = ""
    try:
        with opener(request, timeout=3600) as response:
            headers = getattr(response, "headers", {}) or {}
            content_type = str(headers.get("Content-Type") or headers.get("content-type") or "") if hasattr(headers, "get") else ""
            if content_type and "event-stream" not in content_type.lower():
                return "", "The runs stream was not available.", runtime
            pending = ""
            last_real = time.monotonic()
            while True:
                if stall_expired(last_real, time.monotonic(), stall_after):
                    failure = STALL_TIMEOUT_MESSAGE
                    runtime["stop_fallback"] = "1"
                    stop_run(api_base, api_key, profile, run_id, opener)
                    break
                chunk = response.read(4096)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode()
                pending += chunk.decode("utf-8", "replace")
                if api_key and api_key in pending:
                    pending = pending.replace(api_key, "")
                while "\n\n" in pending:
                    raw, pending = pending.split("\n\n", 1)
                    done, output, failure, last_tool, progressed = _consume(
                        raw + "\n\n",
                        stream,
                        sink,
                        runtime,
                        output,
                        failure,
                        last_tool,
                        api_base,
                        profile,
                        opener,
                        api_key,
                        approval_policy,
                    )
                    if progressed:
                        last_real = time.monotonic()
                    if done:
                        break
                if output or failure:
                    break
    except TimeoutError:
        failure = failure or f"The reply stopped during {last_tool or 'the last step'}."
    except Exception:
        failure = failure or f"The reply stopped during {last_tool or 'the last step'}."
    visible = output.strip() or stream.finish().strip()
    from hermes_swarm.dsml import display_assistant_text

    text = display_assistant_text(visible) if visible else ""
    streamed = stream.finish().strip()
    if not runtime.get("saw_terminal") and not failure and api_base:
        # The events stream closed before run.completed (for example the gateway drops a slow
        # subscriber). Never save the partial streamed text: read the run's full final output.
        full = _completed_output(api_base, api_key, profile, run_id, opener)
        if full and len(full) >= len(text):
            text = display_assistant_text(full) or full
            runtime["saw_terminal"] = "1"
            runtime["recovered_output"] = "1"
    elif runtime.get("saw_terminal") and output.strip() and streamed and len(streamed) > len(output.strip()):
        # Terminal output shorter than what was streamed and the streamed text extends it: keep the longer one.
        if streamed.startswith(output.strip()):
            text = display_assistant_text(streamed) or streamed
    if text:
        return text, "", runtime
    if not failure and not runtime.get("saw_terminal"):
        fetched = fetch_run(api_base, api_key, profile, run_id, opener)
        label = run_end_label(fetched)
        if not label and str(fetched.get("output") or "").strip():
            return str(fetched.get("output") or "").strip(), "", runtime
        failure = label or "Interrupted"
        runtime["stop_fallback"] = "1"
    if failure == STALL_TIMEOUT_MESSAGE:
        runtime["stop_fallback"] = "1"
    if not failure:
        failure = "Interrupted"
        runtime["stop_fallback"] = "1"
    return "", failure, runtime


def _consume(
    block: str,
    stream: DsmlStream,
    sink,
    runtime: dict,
    output: str,
    failure: str,
    last_tool: str,
    api_base: str = "",
    profile: str = "",
    opener=None,
    api_key: str = "",
    approval_policy=None,
) -> tuple[bool, str, str, str, bool]:
    events, _rest = parse_sse_events(block if block.endswith("\n\n") else block + "\n\n")
    done = False
    progressed = False
    for event in events:
        info = interpret_event(event)
        if not info:
            continue
        progressed = True
        if info["kind"] == "tool" and info.get("name"):
            last_tool = str(info["name"])
        if info.get("child_run_id"):
            runtime["child_run_id"] = str(info["child_run_id"])
        if info["kind"] == "approval" and not info.get("run_id"):
            info["run_id"] = str(runtime.get("child_run_id") or runtime.get("run_id") or "")
        choice = approval_policy(info) if approval_policy and info["kind"] in {"approval", "approval_blocked"} else None
        if info["kind"] == "approval_blocked" and opener is not None:
            target = str(info.get("run_id") or runtime.get("child_run_id") or "")
            picked = choice or "deny"
            if target:
                answer_run(api_base, api_key, profile, target, picked, opener)
            if picked == "deny":
                sink({"kind": "notice", "label": str(info.get("detail") or "")})
            continue
        if info["kind"] == "approval" and choice == "once" and opener is not None:
            target = str(info.get("run_id") or runtime.get("run_id") or "")
            if target:
                answer_run(api_base, api_key, profile, target, "once", opener)
            continue
        if info["kind"] == "text" and info.get("text"):
            sink({"kind": "text", "text": stream.push(info["text"])})
            continue
        if info["kind"] == "terminal":
            data = str(event.get("data") or "")
            try:
                payload = json.loads(data) if data.startswith("{") else {}
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                runtime["prompt_tokens"] = str(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                runtime["completion_tokens"] = str(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                if payload.get("model"):
                    runtime["model"] = str(payload.get("model") or "")
            output = str(info.get("output") or "")
            if info.get("status") == "failed":
                reason = str(info.get("error") or "the run failed").strip()
                failure = reason if reason.startswith("Failed:") else f"Failed: {reason}"
            elif info.get("status") == "cancelled":
                failure = "Stopped"
            runtime["saw_terminal"] = "1"
            done = True
        sink(info)
    return done, output, failure, last_tool, progressed
