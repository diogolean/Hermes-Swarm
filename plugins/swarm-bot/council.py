"""Independent model council. Members never see each other.

Hermes 0.23.6 already has Mixture of Agents: ``moa.presets`` lists reference
models plus one aggregator. That aggregator writes a normal assistant reply
and can call tools. Council needs agreements, disagreements, and a reconciled
answer, so it keeps the MoA shape (references first, one judge after) and
runs the calls here with keys the install already has.
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import urllib.request
from pathlib import Path
from typing import Any, Callable

MAX_MEMBERS = 5
CONCURRENCY = 3

# Ids we will offer when that provider already has a key. Free-tier and
# OpenRouter ":free" rows are labeled. Groq is omitted unless a key exists;
# this install has no Groq provider file.
CANDIDATES = (
    {"provider": "deepseek", "id": "deepseek-flash", "label": "DeepSeek V4 Flash", "free": False},
    {"provider": "deepseek", "id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro", "free": False},
    {"provider": "gemini", "id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash", "free": True},
    {"provider": "gemini", "id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash-Lite", "free": True},
    {"provider": "gemini", "id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite", "free": True},
    {"provider": "openai", "id": "gpt-4o-mini", "label": "OpenAI GPT-4o mini", "free": False},
    {"provider": "openrouter", "id": "meta-llama/llama-3.3-70b-instruct:free", "label": "OpenRouter Llama 3.3 70B free", "free": True},
    {"provider": "openrouter", "id": "google/gemma-3-12b-it:free", "label": "OpenRouter Gemma 3 12B free", "free": True},
    {"provider": "deepinfra", "id": "meta-llama/Meta-Llama-3.1-8B-Instruct", "label": "DeepInfra Llama 3.1 8B", "free": False},
    {"provider": "together", "id": "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo", "label": "Together Llama 3.1 8B Turbo", "free": False},
)


class CouncilError(ValueError):
    pass


def _selection():
    path = Path(__file__).resolve().with_name("selection.py")
    spec = importlib.util.spec_from_file_location("swarm_bot_selection_for_council", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_council_prompt(text: str) -> str | None:
    if not (text or "").strip().lower().startswith("/council"):
        return None
    try:
        parsed = _selection().parse_command(text, "council")
    except Exception as exc:
        raise CouncilError(str(exc)) from None
    if parsed is None:
        return None
    return str(parsed["prompt"])


def marker(council_id: str) -> str:
    return f"[[herdz-council:{council_id}]]"


def usable_models(connected: set[str]) -> list[dict[str, Any]]:
    names = {item.strip().lower() for item in connected if item}
    return [dict(row) for row in CANDIDATES if row["provider"] in names]


def default_members(models: list[dict[str, Any]], count: int | None = None) -> list[dict[str, Any]]:
    picked = []
    seen = set()
    for row in models:
        key = (row["provider"], row["id"])
        if key in seen:
            continue
        seen.add(key)
        picked.append({"provider": row["provider"], "id": row["id"], "label": row["label"]})
        if count is not None and len(picked) >= count:
            break
    return picked


def default_judge(models: list[dict[str, Any]]) -> dict[str, str]:
    for row in models:
        if row["provider"] == "deepseek" and row["id"] == "deepseek-flash":
            return {"provider": "deepseek", "id": "deepseek-flash", "label": row["label"]}
    if models:
        row = models[0]
        return {"provider": row["provider"], "id": row["id"], "label": row["label"]}
    return {"provider": "deepseek", "id": "deepseek-flash", "label": "DeepSeek V4 Flash"}


def _clean(text: str) -> str:
    raw = str(text or "").strip()
    if "DSML" not in raw.upper():
        return raw
    return "Tool call"


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            parsed = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _slot(item: dict[str, Any]) -> dict[str, str]:
    return {
        "provider": str(item.get("provider") or "").strip().lower(),
        "id": str(item.get("id") or item.get("model") or "").strip(),
        "label": str(item.get("label") or item.get("id") or "").strip(),
    }


def _member_prompt(prompt: str) -> list[dict[str, str]]:
    return [
        {
            "role": "user",
            "content": (
                "Answer this on your own. You cannot see any other model. "
                "Do not ask questions. Do not mention hidden tool markup.\n\n"
                + prompt
            ),
        }
    ]


def _judge_prompt(prompt: str, members: list[dict[str, Any]]) -> list[dict[str, str]]:
    lines = []
    for index, member in enumerate(members, start=1):
        body = member.get("output") or member.get("error") or "(no answer)"
        lines.append(f"{index}. {member.get('label') or member.get('id')}\n{body}")
    return [
        {
            "role": "user",
            "content": (
                "You are the only judge. The models answered separately and did not see each other. "
                "Reply with JSON only:\n"
                '{"agreements":[""],"disagreements":[""],"answer":""}\n'
                "agreements are claims more than one model shares. "
                "disagreements are claims that conflict. "
                "answer is the reconciled reply.\n\n"
                f"Prompt:\n{prompt}\n\nAnswers:\n" + "\n\n".join(lines)
            ),
        }
    ]


def run_council(
    prompt: str,
    members: list[dict[str, Any]],
    judge: dict[str, Any],
    complete: Callable[[str, str, list[dict[str, str]]], dict[str, Any]],
) -> dict[str, Any]:
    """Run members with at most three calls in flight, then one judge."""
    rows: list[dict[str, Any]] = []
    for item in members:
        if not isinstance(item, dict):
            continue
        if str(item.get("kind") or "") == "agent" or item.get("agent"):
            name = str(item.get("id") or item.get("agent") or "").strip().lower()
            if name:
                rows.append({"kind": "agent", "id": name, "provider": "", "label": str(item.get("label") or name), "status": "queued", "output": "", "error": "", "log": "Queued.", "tokens": None, "cost": ""})
            continue
        slot = _slot(item)
        if slot["id"]:
            rows.append({**slot, "kind": "model", "status": "queued", "output": "", "error": "", "log": "Queued.", "tokens": None, "cost": ""})
    if not rows:
        raise CouncilError("choose at least one model or agent")
    judge_slot = _slot(judge) if judge else {}
    if not judge_slot.get("id"):
        judge_slot = {"provider": "deepseek", "id": "deepseek-flash", "label": "DeepSeek V4 Flash"}

    def one(slot: dict[str, str]) -> dict[str, Any]:
        try:
            result = complete(slot["provider"], slot["id"], _member_prompt(prompt)) or {}
        except Exception as exc:
            result = {"text": "", "error": type(exc).__name__}
        text = _clean(str(result.get("text") or ""))
        error = str(result.get("error") or "")
        if error and slot["provider"] and any(secret in error for secret in ("sk-", "api_key")):
            error = "provider request failed"
        return {
            **slot,
            "status": "error" if error and not text else "done",
            "text": text,
            "output": text,
            "error": error[:160],
            "tokens": {
                "prompt": int(result.get("prompt_tokens") or 0),
                "completion": int(result.get("completion_tokens") or 0),
            },
            "cost": str(result.get("cost") or ""),
        }

    selection = _selection()

    def model_call(row: dict[str, Any]) -> dict[str, Any]:
        return one(row)

    def agent_call(row: dict[str, Any]) -> dict[str, Any]:
        return selection.run_profile(str(row.get("id") or ""), prompt, allowed=selection.allowlist(None))

    selection.run_queued(
        rows,
        model_call=model_call,
        agent_call=agent_call,
        parallel=CONCURRENCY,
        kanban_processes=selection.DEFAULT_KANBAN,
    )
    finished = rows
    try:
        judged = complete(judge_slot["provider"], judge_slot["id"], _judge_prompt(prompt, finished)) or {}
    except Exception as exc:
        judged = {"text": "", "error": type(exc).__name__}
    parsed = _extract_json(str(judged.get("text") or ""))
    agreements = parsed.get("agreements") if isinstance(parsed.get("agreements"), list) else []
    disagreements = parsed.get("disagreements") if isinstance(parsed.get("disagreements"), list) else []
    answer = _clean(str(parsed.get("answer") or judged.get("text") or ""))
    return {
        "id": "c" + secrets.token_hex(5),
        "prompt": _clean(prompt),
        "status": "done" if answer else "error",
        "members": finished,
        "judge": {
            **judge_slot,
            "status": "error" if judged.get("error") and not answer else "done",
            "output": answer,
            "agreements": [_clean(str(item)) for item in agreements if str(item).strip()],
            "disagreements": [_clean(str(item)) for item in disagreements if str(item).strip()],
            "tokens": {
                "prompt": int(judged.get("prompt_tokens") or 0),
                "completion": int(judged.get("completion_tokens") or 0),
            },
            "cost": str(judged.get("cost") or ""),
            "error": str(judged.get("error") or "")[:160],
        },
    }


def _path(home: Path) -> Path:
    return home / "swarm-bot" / "councils"


def save_council(home: Path, record: dict[str, Any]) -> None:
    folder = _path(home)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    target = folder / f"{record['id']}.json"
    temporary = folder / f".{record['id']}.json.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(record, indent=2).encode())
    finally:
        os.close(fd)
    os.replace(temporary, target)
    os.chmod(target, 0o600)


def load_council(home: Path, council_id: str) -> dict[str, Any] | None:
    path = _path(home) / f"{council_id}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def presets_path(home: Path) -> Path:
    return home / "swarm-bot" / "council-presets.json"


def load_presets(home: Path) -> list[dict[str, Any]]:
    path = presets_path(home)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows = payload.get("presets") if isinstance(payload, dict) else None
    return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []


def http_complete(
    provider: str,
    model: str,
    messages: list[dict[str, str]],
    key: str,
    *,
    opener=urllib.request.urlopen,
) -> dict[str, Any]:
    """One direct chat call. The key is never copied into the result."""
    secret = (key or "").strip()
    if not secret:
        return {"text": "", "error": "not connected", "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}

    def scrub(text: str) -> str:
        return (text or "").replace(secret, "").strip()[:160] or "provider request failed"

    try:
        if provider == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            contents = [{"role": "model" if item.get("role") == "assistant" else "user", "parts": [{"text": item.get("content") or ""}]} for item in messages]
            request = urllib.request.Request(
                url,
                data=json.dumps({"contents": contents}).encode(),
                headers={"Content-Type": "application/json", "x-goog-api-key": secret},
                method="POST",
            )
        else:
            urls = {
                "deepseek": "https://api.deepseek.com/v1/chat/completions",
                "openai": "https://api.openai.com/v1/chat/completions",
                "openrouter": "https://openrouter.ai/api/v1/chat/completions",
                "deepinfra": "https://api.deepinfra.com/v1/openai/chat/completions",
                "together": "https://api.together.xyz/v1/chat/completions",
            }
            if provider not in urls:
                return {"text": "", "error": "not connected", "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}
            request = urllib.request.Request(
                urls[provider],
                data=json.dumps({"model": model, "messages": messages}).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {secret}"},
                method="POST",
            )
        with opener(request, timeout=90) as response:
            raw = response.read()
    except Exception as exc:
        return {"text": "", "error": scrub(str(exc)), "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}
    if secret.encode() in raw:
        raw = raw.replace(secret.encode(), b"")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return {"text": "", "error": "provider reply was not JSON", "prompt_tokens": 0, "completion_tokens": 0, "cost": ""}
    text = ""
    prompt_tokens = 0
    completion_tokens = 0
    if provider == "gemini":
        candidates = payload.get("candidates") if isinstance(payload, dict) else None
        if isinstance(candidates, list) and candidates:
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if isinstance(candidates[0], dict) else []
            text = "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict))
        meta = payload.get("usageMetadata") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            prompt_tokens = int(meta.get("promptTokenCount") or 0)
            completion_tokens = int(meta.get("candidatesTokenCount") or 0)
    else:
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            text = str(((choices[0].get("message") or {}).get("content")) or "")
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
    if isinstance(payload, dict) and payload.get("error") and not text:
        err = payload.get("error")
        message = err.get("message") if isinstance(err, dict) else str(err)
        return {"text": "", "error": scrub(str(message)), "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost": ""}
    return {"text": scrub(text) if secret in text else text.strip(), "error": "", "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost": ""}


def save_preset(home: Path, name: str, members: list[dict[str, Any]], judge: dict[str, Any]) -> list[dict[str, Any]]:
    clean = name.strip()[:48]
    if not clean:
        raise CouncilError("name the preset")
    rows = [item for item in load_presets(home) if str(item.get("name") or "") != clean]
    rows.insert(0, {"name": clean, "members": members, "judge": judge if isinstance(judge, dict) else _slot(judge)})
    path = presets_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"presets": rows[:12]}, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return rows[:12]
