"""Panel access to the swarm planner that ships with the swarm-bot plugin."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from hermes_swarm.dsml import plugin_dsml_path


def _plan():
    path = plugin_dsml_path().with_name("swarm_plan.py")
    if not path.is_file():
        raise ImportError(f"swarm planner is missing at {path}")
    spec = importlib.util.spec_from_file_location("herdz_swarm_plan", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_planner = _plan()

BLOCKED_ASSIGNEE = _planner.BLOCKED_ASSIGNEE
MAX_WORKERS = _planner.MAX_WORKERS
PROFILES = _planner.PROFILES
VERIFIER_MODEL_GAP = _planner.VERIFIER_MODEL_GAP
WORKER_MODEL = _planner.WORKER_MODEL
SwarmError = _planner.SwarmError
apply_delegate_result = _planner.apply_delegate_result
assignee_blocked = _planner.assignee_blocked
decomposition_prompt = _planner.decomposition_prompt
fanout_call = _planner.fanout_call
finish_workers = _planner.finish_workers
list_swarms = _planner.list_swarms
load_swarm = _planner.load_swarm
marker = _planner.marker
new_swarm = _planner.new_swarm
parse_swarm_goal = _planner.parse_swarm_goal
plan_from_decomposition = _planner.plan_from_decomposition
swarm_turn_text = _planner.swarm_turn_text
run_analysis = _planner.run_analysis
public_swarm = _planner.public_swarm
reject_blocked = _planner.reject_blocked
save_swarm = _planner.save_swarm
verifier_call = _planner.verifier_call


def verifier_model(home: Path | None) -> str:
    """Optional verifier label from herdz.swarm.verifier_model. The child still uses the parent model."""
    if home is None:
        return os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()
    path = home / "config.yaml"
    if not path.is_file():
        return os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()
    try:
        import yaml
    except ImportError:
        return ""
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return ""
    herdz = payload.get("herdz") if isinstance(payload, dict) else None
    swarm = herdz.get("swarm") if isinstance(herdz, dict) else None
    if isinstance(swarm, dict) and swarm.get("verifier_model"):
        return str(swarm.get("verifier_model") or "").strip()
    return os.environ.get("HERDZ_SWARM_VERIFIER_MODEL", "").strip()


def open_swarm(home: Path, agent: str, goal: str, raw: object = None) -> dict:
    plan = plan_from_decomposition(goal, agent, raw or {}, verifier_model=verifier_model(home))
    record = new_swarm(agent, goal, plan)
    save_swarm(home, record)
    return record
