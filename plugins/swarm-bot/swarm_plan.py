"""Swarm plans for Hermes delegate_task. No hermes_swarm import.

The gateway plugin and the panel load this file. A plan is one parallel
batch (tasks, one group, an output schema), then a verifier task, then a
synthesis the parent writes. Fan-out stays at or under three children.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

PROFILES = (
    "general",
    "research",
    "developer",
    "automation",
    "media",
    "ui-reverse",
    "search-atlas-priority",
)
BLOCKED_ASSIGNEE = "captain-first-mate"
WORKER_MODEL = "deepseek-flash"
MAX_WORKERS = 3
# Hermes 0.23.6 delegate_task has no per-task model field. auxiliary.review
# pins the built-in reviewer, not this verifier child. Workers stay on the
# parent model, which HERDZ keeps at deepseek-flash.
VERIFIER_MODEL_GAP = (
    "Hermes 0.23.6 delegate_task cannot set a per-task model, and advanced-delegation "
    "is not enabled here. Tool-using workers stay on the parent model. "
    "Analysis-only workers and the verifier use a direct call when that provider key already exists."
)

_ASSIGNEE_KEYS = frozenset({"profile", "assignee", "assigned_to", "owner", "role"})
_ID = re.compile(r"^s[a-f0-9]{10}$")
_MARKER = re.compile(r"\[\[herdz-swarm:(s[a-f0-9]{10})\]\]")

WORKER_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary"],
}
VERIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "accepted": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["accepted"],
}


class SwarmError(ValueError):
    pass


def _selection():
    path = Path(__file__).resolve().with_name("selection.py")
    spec = importlib.util.spec_from_file_location("swarm_bot_selection", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def swarm_turn_text(goal: str) -> str:
    """Normal user turn. The profile agent calls delegate_task itself."""
    return (
        "Follow the swarm-playbook skill. Do not ask clarifying questions. "
        "Decompose this goal and call delegate_task yourself with tasks, one shared group, "
        "and an output_schema. Then check the results and write the synthesis.\n\n"
        f"Goal: {goal}"
    )


def parse_swarm_goal(text: str) -> str | None:
    """Return the goal after ``/swarm``, or None when this is not a swarm."""
    if not (text or "").strip().lower().startswith("/swarm"):
        return None
    try:
        parsed = _selection().parse_command(text, "swarm")
    except Exception as exc:
        raise SwarmError(str(exc)) from None
    if parsed is None:
        return None
    return str(parsed["prompt"])


def marker(swarm_id: str) -> str:
    return f"[[herdz-swarm:{swarm_id}]]"


def marker_ids(text: str) -> list[str]:
    return _MARKER.findall(text or "")


def _blocked(value: object) -> bool:
    return str(value or "").strip().lower() == BLOCKED_ASSIGNEE


def assignee_blocked(payload: object) -> bool:
    """True when an assignee field names captain-first-mate."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in _ASSIGNEE_KEYS and _blocked(value):
                return True
            if assignee_blocked(value):
                return True
        return False
    if isinstance(payload, list):
        return any(assignee_blocked(item) for item in payload)
    return False


def reject_blocked(payload: object) -> None:
    if assignee_blocked(payload):
        raise SwarmError("captain-first-mate cannot be assigned swarm work")


def _profile(value: object, parent: str) -> str:
    name = str(value or "").strip().lower()
    if _blocked(name):
        raise SwarmError("captain-first-mate cannot be assigned swarm work")
    if name in PROFILES:
        return name
    return parent if parent in PROFILES else "general"


def _clean_display(text: str) -> str:
    raw = text or ""
    if "DSML" not in raw and "dsml" not in raw.lower():
        return raw.strip()
    try:
        path = Path(__file__).resolve().with_name("dsml.py")
        import importlib.util

        spec = importlib.util.spec_from_file_location("swarm_bot_dsml_for_plan", path)
        if spec is None or spec.loader is None:
            raise ImportError(path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        visible, calls = module.split_dsml(raw)
    except Exception:
        visible, calls = raw, []
    visible = str(visible or "").strip()
    if visible and "DSML" not in visible.upper():
        return visible
    if calls or "DSML" in raw.upper():
        return "Tool call"
    return visible


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            parsed = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def guess_provider(model: str, explicit: str = "") -> str:
    name = str(explicit or "").strip().lower()
    if name:
        return name
    text = str(model or "").strip()
    if text in {WORKER_MODEL, "deepseek-v4-pro"}:
        return "deepseek"
    if text.startswith("gemini"):
        return "gemini"
    if text.startswith("gpt-"):
        return "openai"
    if "/" in text:
        return "openrouter"
    return "deepseek"


def _worker(
    index: int,
    title: str,
    profile: str,
    goal: str,
    context: str,
    *,
    model: str = WORKER_MODEL,
    provider: str = "deepseek",
    tools: bool = True,
) -> dict[str, Any]:
    return {
        "id": f"w{index}",
        "title": title[:80] or goal[:60],
        "profile": profile,
        "goal": goal,
        "context": context[:2000],
        "model": model or WORKER_MODEL,
        "provider": provider or "deepseek",
        "tools": bool(tools),
        "status": "thinking",
        "log": "Queued for Hermes delegate_task." if tools else f"Analysis only on {model}. No tools.",
        "output": "",
        "tokens": None,
        "cost": "",
    }


def _default_workers(goal: str, parent: str) -> list[dict[str, Any]]:
    parent = parent if parent in PROFILES else "general"
    second = "research" if parent != "research" else "developer"
    return [
        _worker(1, "First slice", parent, goal, "Do this slice only. Do not ask questions. Do not delegate."),
        _worker(2, "Second slice", second, goal, "Check the goal from this profile. Do not ask questions. Do not delegate."),
    ]


def plan_from_decomposition(goal: str, parent: str, raw: object, *, verifier_model: str = "") -> dict[str, Any]:
    """Turn a model JSON object into a small delegate_task plan."""
    parent_name = parent if parent in PROFILES else "general"
    data = raw if isinstance(raw, dict) else _extract_json(str(raw or ""))
    reject_blocked(data)
    incoming = data.get("workers") if isinstance(data.get("workers"), list) else []
    test_command = str(data.get("test_command") or "").strip()
    try:
        best = int(data.get("best_of_n") or 0)
    except (TypeError, ValueError):
        best = 0
    if best not in (2, 3) or not test_command:
        best = 0
        test_command = ""
    workers: list[dict[str, Any]] = []
    for item in incoming:
        if not isinstance(item, dict):
            continue
        reject_blocked(item)
        piece = str(item.get("goal") or item.get("title") or "").strip()
        if not piece:
            continue
        title = str(item.get("title") or piece).strip()
        requested_model = str(item.get("model") or WORKER_MODEL).strip() or WORKER_MODEL
        explicit_tools = item.get("tools")
        tools = bool(explicit_tools) if explicit_tools is not None else requested_model == WORKER_MODEL
        if tools:
            model, provider = WORKER_MODEL, "deepseek"
        else:
            model = requested_model
            provider = guess_provider(model, str(item.get("provider") or ""))
        workers.append(
            _worker(
                len(workers) + 1,
                title,
                _profile(item.get("profile"), parent_name),
                piece,
                str(item.get("context") or ""),
                model=model,
                provider=provider,
                tools=tools,
            )
        )
    if best and workers:
        base = workers[0]
        workers = []
        for index in range(1, best + 1):
            workers.append(
                _worker(
                    index,
                    f"{base['title']} · try {index}",
                    base["profile"],
                    base["goal"],
                    f"{base['context']}\nExecutable test: {test_command}\nCandidate {index} of {best}. Take a different approach.".strip(),
                )
            )
    if not workers:
        workers = _default_workers(goal, parent_name)
    requested = str(verifier_model or "").strip()
    verifier_model_name = requested or WORKER_MODEL
    return {
        "goal": goal.strip(),
        "parent": parent_name,
        "group": "",
        "workers": workers,
        "verifier": {
            "id": "verifier",
            "title": "Verifier",
            "profile": parent_name,
            "model": verifier_model_name,
            "provider": guess_provider(verifier_model_name),
            "requested_model": requested,
            "model_gap": False,
            "tools": False,
            "status": "thinking",
            "log": (
                "Analysis only, no tools."
                if verifier_model_name == WORKER_MODEL
                else f"Direct call on {verifier_model_name}. No tools."
            ),
            "output": "",
            "tokens": None,
            "cost": "",
        },
        "synthesis": {
            "id": "synthesis",
            "title": "Synthesis",
            "model": WORKER_MODEL,
            "status": "thinking",
            "log": "The parent writes the final answer after the verifier.",
            "output": "",
        },
        "best_of_n": best,
        "test_command": test_command,
    }


def run_analysis(plan: dict[str, Any], complete: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """Direct calls for analysis-only workers and a verifier that names another model."""
    jobs: list[tuple[str, dict[str, Any]]] = []
    for worker in plan.get("workers") or []:
        if isinstance(worker, dict) and not worker.get("tools", True):
            jobs.append(("worker", worker))
    verifier = plan.get("verifier") if isinstance(plan.get("verifier"), dict) else {}
    if verifier.get("requested_model"):
        jobs.append(("verifier", verifier))
    if not jobs:
        return plan

    def work(job: tuple[str, dict[str, Any]]) -> None:
        kind, row = job
        if kind == "verifier":
            notes = [str(item.get("output") or item.get("log") or "") for item in (plan.get("workers") or []) if isinstance(item, dict)]
            content = "Check these worker results. Accept only what follows from them.\n" + "\n".join(f"- {item}" for item in notes if item)
        else:
            content = f"{row.get('goal') or ''}\n{row.get('context') or ''}".strip()
        try:
            result = complete(str(row.get("provider") or ""), str(row.get("model") or ""), [{"role": "user", "content": content}]) or {}
        except Exception as exc:
            result = {"text": "", "error": type(exc).__name__}
        text = _clean_display(str(result.get("text") or ""))
        error = str(result.get("error") or "")
        row["status"] = "error" if error and not text else "done"
        row["output"] = text
        row["log"] = text or error[:160] or row.get("log") or ""
        prompt = int(result.get("prompt_tokens") or 0)
        completion = int(result.get("completion_tokens") or 0)
        if prompt or completion:
            row["tokens"] = {"prompt": prompt, "completion": completion}
        if result.get("cost"):
            row["cost"] = str(result.get("cost"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(work, jobs))
    _refresh_synthesis(plan)
    return plan


def new_swarm(agent: str, goal: str, plan: dict[str, Any]) -> dict[str, Any]:
    swarm_id = "s" + secrets.token_hex(5)
    plan = dict(plan)
    plan["group"] = f"swarm-{swarm_id}"
    plan["id"] = swarm_id
    plan["agent"] = agent if agent in PROFILES else "general"
    plan["status"] = "thinking"
    plan["created"] = time.time()
    return plan


def _active_path(home: Path) -> Path:
    return home / "swarm-bot" / "active-swarm.json"


def mark_swarm_turn(home: Path, session_id: str, turn_id: str, swarm_id: str = "") -> None:
    """Remember which swarm this session turn may update. An older record is not it."""
    path = _active_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_swarm_turn(home)
    created = time.time()
    same_turn = (
        str(existing.get("session_id") or "") == session_id
        and str(existing.get("turn_id") or "") == turn_id
    )
    if not swarm_id and same_turn and existing.get("swarm_id"):
        swarm_id = str(existing.get("swarm_id") or "")
        created = float(existing.get("created") or created)
    payload = {
        "session_id": session_id,
        "turn_id": turn_id,
        "swarm_id": swarm_id,
        "created": created,
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def load_swarm_turn(home: Path) -> dict[str, Any]:
    path = _active_path(home)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def swarm_for_turn(home: Path, session_id: str, turn_id: str = "") -> dict[str, Any] | None:
    """The thinking record for this session turn. A leftover from another turn is ignored."""
    active = load_swarm_turn(home)
    if not active:
        return None
    if session_id and str(active.get("session_id") or "") not in {"", session_id}:
        return None
    if turn_id and str(active.get("turn_id") or "") not in {"", turn_id}:
        return None
    named = str(active.get("swarm_id") or "")
    if named:
        record = load_swarm(home, named)
        if record and record.get("status") == "thinking":
            return record
        return None
    mark = float(active.get("created") or 0)
    matches = []
    for record in list_swarms(home):
        if record.get("status") != "thinking":
            continue
        if float(record.get("created") or 0) + 1 < mark:
            continue
        stored = str(record.get("session_id") or "")
        if session_id and stored and stored != session_id:
            continue
        matches.append(record)
    if not matches:
        return None
    matches.sort(key=lambda item: float(item.get("created") or 0))
    return matches[-1]


def fanout_call(plan: dict[str, Any]) -> dict[str, Any]:
    """Hermes delegate_task arguments for the parallel workers."""
    reject_blocked(plan)
    group = str(plan.get("group") or "swarm")
    tasks = []
    for worker in plan.get("workers") or []:
        if not isinstance(worker, dict) or not worker.get("tools", True):
            continue
        profile = _profile(worker.get("profile"), str(plan.get("parent") or "general"))
        tasks.append(
            {
                "goal": str(worker.get("goal") or worker.get("title") or ""),
                "context": (
                    f"{worker.get('context') or ''}\n"
                    f"Profile hint: {profile}. Model: {WORKER_MODEL}. "
                    "Do not delegate. Do not ask clarifying questions."
                ).strip(),
                "output_schema": WORKER_SCHEMA,
                "group": group,
            }
        )
    return {"tasks": tasks}


def verifier_call(plan: dict[str, Any], summaries: list[str]) -> dict[str, Any]:
    joined = "\n".join(f"- {item}" for item in summaries if item) or "- (no worker summary yet)"
    requested = str((plan.get("verifier") or {}).get("requested_model") or "").strip()
    note = f"\nRequested verifier model: {requested}. {VERIFIER_MODEL_GAP}" if requested else f"\n{VERIFIER_MODEL_GAP}"
    return {
        "tasks": [
            {
                "goal": "Check the worker results. Accept only claims that follow from those results.",
                "context": f"Worker results:\n{joined}{note}",
                "output_schema": VERIFIER_SCHEMA,
                "group": f"{plan.get('group') or 'swarm'}-verify",
            }
        ]
    }


def _usage(item: dict[str, Any]) -> tuple[dict[str, int] | None, str]:
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else item.get("tokens")
    tokens = None
    if isinstance(usage, dict):
        prompt = usage.get("prompt") or usage.get("prompt_tokens") or usage.get("input")
        completion = usage.get("completion") or usage.get("completion_tokens") or usage.get("output")
        if isinstance(prompt, int) or isinstance(completion, int):
            tokens = {"prompt": int(prompt or 0), "completion": int(completion or 0)}
    cost = str(item.get("cost") or item.get("cost_usd") or "")
    return tokens, cost


def _settle_row(row: dict[str, Any]) -> None:
    """A finished swarm has no row left on thinking or queued."""
    status = str(row.get("status") or "")
    if status in {"done", "error", "skipped"}:
        return
    if str(row.get("output") or "").strip():
        row["status"] = "done"
        return
    row["status"] = "skipped"
    row["log"] = "Skipped."


def finish_workers(record: dict[str, Any], workers: list) -> str:
    """Close a swarm after its queue. Error only when every worker failed."""
    rows = [item for item in workers if isinstance(item, dict)]
    for row in rows:
        _settle_row(row)
    for key in ("verifier", "synthesis"):
        extra = record.get(key)
        if isinstance(extra, dict):
            _settle_row(extra)
    succeeded = any(item.get("status") == "done" for item in rows)
    failed = any(item.get("status") == "error" for item in rows)
    status = "error" if rows and failed and not succeeded else "done"
    record["status"] = status
    return status


def apply_delegate_result(plan: dict[str, Any], result: object, *, kind: str = "workers") -> dict[str, Any]:
    """Fold a delegate_task result into worker, verifier, or synthesis rows."""
    payload = result if isinstance(result, dict) else _extract_json(str(result or ""))
    error = ""
    if isinstance(payload, dict) and payload.get("error"):
        error = str(payload.get("error"))
    rows = payload.get("results") if isinstance(payload, dict) and isinstance(payload.get("results"), list) else None
    if rows is None and isinstance(payload, dict) and isinstance(payload.get("tasks"), list) and not error:
        rows = payload.get("tasks")
    if error or not isinstance(rows, list):
        message = _clean_display(error or "delegate_task did not return worker results")
        targets = plan.get("workers") if kind == "workers" else [plan.get("verifier") or {}]
        for target in targets:
            if isinstance(target, dict):
                target["status"] = "error"
                target["log"] = message
        plan["status"] = "error"
        return plan
    targets = plan.get("workers") if kind == "workers" else [plan.get("verifier") or {}]
    for index, item in enumerate(rows):
        if index >= len(targets) or not isinstance(item, dict):
            continue
        target = targets[index]
        status = str(item.get("status") or "").lower()
        if status in {"error", "failed", "timeout"}:
            target["status"] = "error"
        elif status in {"completed", "complete", "done", "success"}:
            target["status"] = "done"
        text = _clean_display(str(item.get("summary") or item.get("output") or item.get("error") or ""))
        if target["status"] == "error":
            target["log"] = text or "The worker failed."
        elif text:
            target["output"] = text
            target["log"] = text
        tokens, cost = _usage(item)
        if tokens:
            target["tokens"] = tokens
        if cost:
            target["cost"] = cost
    _refresh_synthesis(plan)
    return plan


def _refresh_synthesis(plan: dict[str, Any]) -> None:
    workers = [item for item in (plan.get("workers") or []) if isinstance(item, dict)]
    verifier = plan.get("verifier") if isinstance(plan.get("verifier"), dict) else {}
    synthesis = plan.get("synthesis") if isinstance(plan.get("synthesis"), dict) else {}
    if any(item.get("status") == "error" for item in workers) or verifier.get("status") == "error":
        plan["status"] = "error"
    elif workers and all(item.get("status") == "done" for item in workers) and verifier.get("status") == "done":
        lines = [str(item.get("output") or "").strip() for item in workers]
        lines = [line for line in lines if line]
        verdict = str(verifier.get("output") or "").strip()
        synthesis["status"] = "done"
        synthesis["output"] = _clean_display("\n".join(lines + ([f"Verifier: {verdict}"] if verdict else [])))
        synthesis["log"] = synthesis["output"]
        plan["status"] = "done"
    elif any(item.get("status") == "error" for item in (*workers, verifier)):
        plan["status"] = "error"
    else:
        plan["status"] = "thinking"


def _swarm_dir(home: Path) -> Path:
    return home / "swarm-bot" / "swarms"


def save_swarm(home: Path, plan: dict[str, Any]) -> None:
    swarm_id = str(plan.get("id") or "")
    if not _ID.fullmatch(swarm_id):
        raise SwarmError("invalid swarm id")
    folder = _swarm_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    target = folder / f"{swarm_id}.json"
    blob = json.dumps(plan, indent=2).encode()
    temporary = folder / f".{swarm_id}.json.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, blob)
    finally:
        os.close(fd)
    os.replace(temporary, target)
    os.chmod(target, 0o600)


def load_swarm(home: Path, swarm_id: str) -> dict[str, Any] | None:
    if not _ID.fullmatch(swarm_id or ""):
        return None
    path = _swarm_dir(home) / f"{swarm_id}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def list_swarms(home: Path, agent: str = "") -> list[dict[str, Any]]:
    folder = _swarm_dir(home)
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("s*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if agent and str(payload.get("agent") or "") != agent:
            continue
        rows.append(payload)
    rows.sort(key=lambda item: str(item.get("id") or ""), reverse=True)
    return rows


def public_swarm(plan: dict[str, Any]) -> dict[str, Any]:
    """Client view. Logs and outputs never include raw DSML."""

    def row(item: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(item)
        cleaned["log"] = _clean_display(str(item.get("log") or ""))
        cleaned["output"] = _clean_display(str(item.get("output") or ""))
        cleaned["title"] = _clean_display(str(item.get("title") or "")) or str(item.get("title") or "")
        return cleaned

    out = dict(plan)
    out["goal"] = _clean_display(str(plan.get("goal") or ""))
    out["workers"] = [row(item) for item in (plan.get("workers") or []) if isinstance(item, dict)]
    if isinstance(plan.get("verifier"), dict):
        out["verifier"] = row(plan["verifier"])
    if isinstance(plan.get("synthesis"), dict):
        out["synthesis"] = row(plan["synthesis"])
    out.pop("delegate", None)
    return out


def decomposition_prompt(goal: str) -> str:
    names = ", ".join(PROFILES)
    return (
        "Decompose this goal for a Hermes swarm. Do not ask questions. "
        "Reply with JSON only, no prose and no tool markup.\n"
        '{"workers":[{"title":"","profile":"","goal":"","context":""}],"best_of_n":0,"test_command":""}\n'
        f"profile is one of: {names}. Never use {BLOCKED_ASSIGNEE}. "
        "Use at most 3 workers. Set best_of_n to 2 or 3 only when test_command is an executable test; otherwise 0.\n"
        f"Goal: {goal}"
    )
