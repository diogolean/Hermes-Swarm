"""Panel access to run selection: agents, models, and the queue."""

from __future__ import annotations

import importlib.util

from hermes_swarm.dsml import plugin_dsml_path


def _module():
    path = plugin_dsml_path().with_name("selection.py")
    spec = importlib.util.spec_from_file_location("herdz_selection", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_selection = _module()

BLOCKED = _selection.BLOCKED
PROFILES = _selection.PROFILES
SelectionError = _selection.SelectionError
allowlist = _selection.allowlist
limits = _selection.limits
load_last = _selection.load_last
normalize_pick = _selection.normalize_pick
parse_command = _selection.parse_command
run_profile = _selection.run_profile
run_queued = _selection.run_queued
save_last = _selection.save_last


def picks_from(message: str, command: str, body: dict | None, home, mode: str) -> tuple[str | None, list[dict]]:
    """Prompt plus picks. Body rows win over the slash line, then the last run."""
    parsed = parse_command(message, command)
    if parsed is None:
        return None, []
    prompt = str(parsed["prompt"])
    allowed = allowlist(home)
    raw = list(parsed["picks"])
    extra = body or {}
    posted = extra.get("members") or extra.get("workers")
    if isinstance(posted, list) and posted:
        raw = posted
    picks = [normalize_pick(item, allowed) for item in raw if isinstance(item, dict)]
    if not picks:
        remembered = load_last(home, mode) if home is not None else {}
        remembered_rows = remembered.get("picks") if isinstance(remembered, dict) else None
        if isinstance(remembered_rows, list):
            picks = [normalize_pick(item, allowed) for item in remembered_rows if isinstance(item, dict)]
    if home is not None and picks:
        tail = extra.get("judge") if command == "council" else extra.get("verifier")
        save_last(home, mode, {"picks": picks, "tail": tail if isinstance(tail, dict) else {}})
    return prompt, picks
