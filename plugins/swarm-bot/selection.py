"""Per-run agent and model picks for swarm and council.

A pick is either a HERDZ profile (its own tools, SOUL, and model) or a bare
model with no tools. There is no cap on how many rows a run may have. Direct
model calls run ``parallel`` at a time (default 3). Profile runs, the same
budget as Kanban, run ``kanban_processes`` at a time (default 2). The rest
stay queued.

Profile work uses ``hermes -p <profile> chat -Q -q``, which loads that profile.
``-Q`` keeps the CLI banner out of the answer.
The dispatcher allowlist is these six profiles. captain-first-mate is
never accepted.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

PROFILES = (
    "general",
    "research",
    "developer",
    "automation",
    "media",
    "ui-reverse",
)
BLOCKED = "captain-first-mate"
DEFAULT_PARALLEL = 3
DEFAULT_KANBAN = 2


class SelectionError(ValueError):
    pass


def allowlist(home: Path | None = None) -> tuple[str, ...]:
    """Profiles the dispatcher may claim. captain-first-mate is dropped if present."""
    names = list(PROFILES)
    if home is not None:
        path = home / "config.yaml"
        if path.is_file():
            try:
                import yaml
            except ImportError:
                payload = {}
            else:
                try:
                    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                except Exception:
                    payload = {}
            kanban = payload.get("kanban") if isinstance(payload, dict) else None
            listed = kanban.get("dispatch_profiles") if isinstance(kanban, dict) else None
            if isinstance(listed, list) and listed:
                names = [str(item).strip().lower() for item in listed if str(item).strip()]
    clean = []
    for name in names:
        if name == BLOCKED or name not in PROFILES:
            continue
        if name not in clean:
            clean.append(name)
    return tuple(clean)


def limits(home: Path | None = None) -> dict[str, int]:
    parallel, kanban = DEFAULT_PARALLEL, DEFAULT_KANBAN
    if home is not None and (home / "config.yaml").is_file():
        try:
            import yaml
        except ImportError:
            payload = {}
        else:
            try:
                payload = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
            except Exception:
                payload = {}
        swarm = {}
        herdz = payload.get("herdz") if isinstance(payload, dict) else None
        if isinstance(herdz, dict) and isinstance(herdz.get("swarm"), dict):
            swarm = herdz["swarm"]
        try:
            parallel = max(1, int(swarm.get("parallel") or parallel))
        except (TypeError, ValueError):
            parallel = DEFAULT_PARALLEL
        try:
            kanban = max(1, int(swarm.get("kanban_processes") or kanban))
        except (TypeError, ValueError):
            kanban = DEFAULT_KANBAN
    return {"parallel": parallel, "kanban_processes": kanban}


def _reject_name(name: str) -> str:
    clean = (name or "").strip().lower()
    if clean == BLOCKED or "captain-first-mate" in clean:
        raise SelectionError("captain-first-mate cannot be selected")
    return clean


def parse_command(text: str, command: str) -> dict[str, Any] | None:
    """Parse ``/command [@agent|model:id]... prompt``. None when it is not that command."""
    raw = (text or "").strip()
    prefix = "/" + command
    if not raw.lower().startswith(prefix):
        return None
    glued_bot = raw.lower().startswith(prefix + "@")
    rest = raw[len(prefix) :].lstrip()
    words = rest.split()
    if glued_bot and words and words[0].startswith("@"):
        words = words[1:]
    picks: list[dict[str, str]] = []
    prompt_at = 0
    for index, word in enumerate(words):
        if word.startswith("@"):
            name = _reject_name(word[1:])
            if name not in PROFILES:
                raise SelectionError(f"unknown agent {name}")
            picks.append({"kind": "agent", "id": name})
            prompt_at = index + 1
            continue
        if word.lower().startswith("model:"):
            model = word.split(":", 1)[1].strip()
            if not model:
                raise SelectionError("model: needs a model id")
            _reject_name(model)
            provider = "openrouter" if "/" in model else ""
            if model.startswith("gemini"):
                provider = "gemini"
            elif model.startswith("gpt-"):
                provider = "openai"
            elif model in {"deepseek-flash", "deepseek-v4-pro"}:
                provider = "deepseek"
            picks.append({"kind": "model", "id": model, "provider": provider})
            prompt_at = index + 1
            continue
        prompt_at = index
        break
    prompt = " ".join(words[prompt_at:]).strip()
    if not prompt:
        raise SelectionError(f"Usage: /{command} <prompt>")
    return {"prompt": prompt, "picks": picks}


def normalize_pick(item: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, str]:
    kind = str(item.get("kind") or ("agent" if item.get("agent") else "model")).strip().lower()
    if kind == "agent":
        name = _reject_name(str(item.get("id") or item.get("agent") or ""))
        if name not in allowed:
            raise SelectionError(f"unknown agent {name}")
        return {"kind": "agent", "id": name, "provider": "", "label": name}
    model = _reject_name(str(item.get("id") or item.get("model") or ""))
    if not model:
        raise SelectionError("choose a model")
    provider = str(item.get("provider") or "").strip().lower()
    return {"kind": "model", "id": model, "provider": provider, "label": str(item.get("label") or model)}


def _last_path(home: Path, mode: str) -> Path:
    return home / "swarm-bot" / f"last-{mode}.json"


def load_last(home: Path, mode: str) -> dict[str, Any]:
    path = _last_path(home, mode)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_last(home: Path, mode: str, payload: dict[str, Any]) -> None:
    path = _last_path(home, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def run_profile(profile: str, prompt: str, *, allowed: tuple[str, ...] = PROFILES) -> dict[str, Any]:
    """One profile turn. ``HERDZ_PROFILE_RUNNER=skip`` does not start Hermes."""
    name = _reject_name(profile)
    if name not in allowed:
        raise SelectionError(f"unknown agent {name}")
    if os.environ.get("HERDZ_PROFILE_RUNNER") == "skip":
        return {"text": "", "error": "", "skipped": True}
    try:
        completed = subprocess.run(
            ["hermes", "-p", name, "chat", "-Q", "-q", prompt],
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except FileNotFoundError:
        return {"text": "", "error": "hermes is not on PATH"}
    except subprocess.TimeoutExpired:
        return {"text": "", "error": "the profile run timed out"}
    text = (completed.stdout or "").strip()
    if completed.returncode != 0 and not text:
        err = (completed.stderr or "").strip().splitlines()
        return {"text": "", "error": (err[-1] if err else "the profile run failed")[:160]}
    return {"text": text, "error": ""}


def run_queued(
    rows: list[dict[str, Any]],
    *,
    model_call: Callable[[dict[str, Any]], dict[str, Any]],
    agent_call: Callable[[dict[str, Any]], dict[str, Any]],
    parallel: int = DEFAULT_PARALLEL,
    kanban_processes: int = DEFAULT_KANBAN,
    on_update: Callable[[], None] | None = None,
) -> None:
    """Start rows up to the two caps. The rest stay queued until a slot frees."""
    model_gate = threading.Semaphore(max(1, parallel))
    agent_gate = threading.Semaphore(max(1, kanban_processes))

    def go(row: dict[str, Any]) -> None:
        gate = agent_gate if row.get("kind") == "agent" else model_gate
        with gate:
            row["status"] = "thinking"
            if on_update:
                on_update()
            try:
                result = agent_call(row) if row.get("kind") == "agent" else model_call(row)
            except Exception as exc:
                result = {"text": "", "error": type(exc).__name__}
            text = str((result or {}).get("text") or (result or {}).get("output") or "").strip()
            error = str((result or {}).get("error") or "")
            if "DSML" in text.upper():
                text = "Tool call"
            row["output"] = text
            row["log"] = text or error[:160]
            row["status"] = "error" if error and not text else "done"
            if result and result.get("cost"):
                row["cost"] = str(result.get("cost"))
            prompt = int((result or {}).get("prompt_tokens") or 0)
            completion = int((result or {}).get("completion_tokens") or 0)
            if prompt or completion:
                row["tokens"] = {"prompt": prompt, "completion": completion}
            if on_update:
                on_update()

    for row in rows:
        row["status"] = "queued"
        row.setdefault("log", "Queued.")
    if on_update:
        on_update()
    threads = [threading.Thread(target=go, args=(row,), daemon=True) for row in rows]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
