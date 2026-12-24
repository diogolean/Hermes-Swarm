"""Deterministic host watchdog for HERDZ.

Checks stay on the host. A healthy or unchanged snapshot exits without calling
any model. Captain profiles, SSH keys, and the Docker socket stay out of the
agent container.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import yaml

from hermes_swarm.health_status import (
    fingerprint_issues,
    load_status,
    write_status,
)
from hermes_swarm.hermes_skills import is_captain
from hermes_swarm.hermes_transcript import SKIP_PROFILES

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]

HEARTBEAT_MAX_AGE = 180
STUCK_RUN_SECONDS = 900
LOG_TAIL_BYTES = 64_000
COOLDOWN_SECONDS = 900
ERROR_MARKERS = ("ERROR", "Traceback (most recent call last)", "CRITICAL")


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, check=False, capture_output=True, text=True, timeout=20)


def _issue(ident: str, summary: str, severity: str = "error") -> dict[str, str]:
    return {"id": ident, "severity": severity, "summary": summary[:240]}


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _heartbeat_paths(home: Path) -> list[Path]:
    return [
        home / "state" / "gateway.heartbeat",
        home / "gateway_heartbeats",
        home / "swarm-bot" / "gateway.heartbeat",
        home / "gateway.heartbeat",
    ]


def check_heartbeat(home: Path, *, now: float | None = None) -> list[dict[str, str]]:
    stamp = float(now if now is not None else time.time())
    found = [path for path in _heartbeat_paths(home) if path.exists()]
    if not found:
        return [_issue("gateway-heartbeat", "Gateway heartbeat file is missing.", "warning")]
    newest = 0.0
    for path in found:
        if path.is_dir():
            for child in path.iterdir():
                try:
                    newest = max(newest, child.stat().st_mtime)
                except OSError:
                    continue
            continue
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
        payload = _read_json(path) if path.suffix == ".json" or path.name.endswith("heartbeats") else None
        if isinstance(payload, dict):
            for key in ("at", "timestamp", "updated_at", "time"):
                try:
                    newest = max(newest, float(payload.get(key) or 0))
                except (TypeError, ValueError):
                    continue
    if newest <= 0:
        return [_issue("gateway-heartbeat", "Gateway heartbeat could not be read.")]
    age = stamp - newest
    if age > HEARTBEAT_MAX_AGE:
        return [_issue("gateway-heartbeat", f"Gateway heartbeat is stale ({int(age)}s).")]
    return []


def check_docker(runner: Runner | None = None) -> list[dict[str, str]]:
    run = runner or _default_runner
    try:
        completed = run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"])
    except (OSError, subprocess.TimeoutExpired):
        return [_issue("docker", "docker ps could not run on the host.", "warning")]
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "docker ps failed").strip().splitlines()
        return [_issue("docker", (detail[0] if detail else "docker ps failed")[:240], "warning")]
    issues: list[dict[str, str]] = []
    seen_gateway = False
    for line in (completed.stdout or "").splitlines():
        name, _, status = line.partition("\t")
        folded = name.lower()
        if "captain" in folded or "first-mate" in folded or "firstmate" in folded:
            continue
        if "hermes-swarm-gateway" in folded or folded.endswith("gateway-1"):
            seen_gateway = True
        lowered = status.lower()
        if "unhealthy" in lowered or lowered.startswith("exited") or "restarting" in lowered:
            issues.append(_issue("docker:" + name[:40], f"Container {name} is {status}."))
    if not seen_gateway:
        issues.append(_issue("docker-gateway", "hermes-swarm-gateway container is not running."))
    return issues


def check_panel_service(runner: Runner | None = None) -> list[dict[str, str]]:
    run = runner or _default_runner
    try:
        completed = run(["systemctl", "is-active", "hermes-swarm-bot"])
    except (OSError, subprocess.TimeoutExpired):
        return [_issue("panel-service", "systemctl could not check hermes-swarm-bot.", "warning")]
    state = (completed.stdout or "").strip() or (completed.stderr or "").strip() or "unknown"
    if state != "active":
        return [_issue("panel-service", f"hermes-swarm-bot is {state}.")]
    return []


def _profile_configs(home: Path) -> list[tuple[str, Path]]:
    rows = [("general", home / "config.yaml")]
    root = home / "profiles"
    if not root.is_dir():
        return rows
    for child in sorted(root.iterdir()):
        if not child.is_dir() or is_captain(child.name) or child.name in SKIP_PROFILES:
            continue
        rows.append((child.name, child / "config.yaml"))
    return rows


def check_profile_yaml(home: Path) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for name, path in _profile_configs(home):
        if is_captain(name):
            continue
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            issues.append(_issue("yaml:" + name, f"{name} config.yaml is invalid: {exc}"))
            continue
        if loaded is None:
            continue
        if not isinstance(loaded, dict):
            issues.append(_issue("yaml:" + name, f"{name} config.yaml is not a mapping."))
    return issues


def _cursor_path(home: Path) -> Path:
    return home / "swarm-bot" / "watchdog-log-cursors.json"


def _load_cursors(home: Path) -> dict[str, int]:
    payload = _read_json(_cursor_path(home))
    if not isinstance(payload, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in payload.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def _save_cursors(home: Path, cursors: dict[str, int]) -> None:
    path = _cursor_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cursors, indent=2) + "\n", encoding="utf-8")


def _log_files(home: Path) -> list[Path]:
    found: list[Path] = []
    for folder in (home / "logs", home / "swarm-bot" / "logs", Path("/var/log")):
        if not folder.is_dir():
            continue
        for path in folder.glob("*.log"):
            name = path.name.lower()
            if "captain" in name or "first-mate" in name or "firstmate" in name:
                continue
            if folder == Path("/var/log") and "hermes" not in name and "swarm" not in name:
                continue
            found.append(path)
    return found[:24]


def check_new_errors(home: Path) -> list[dict[str, str]]:
    cursors = _load_cursors(home)
    issues: list[dict[str, str]] = []
    for path in _log_files(home):
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset = int(cursors.get(key) or 0)
        if offset > size:
            offset = 0
        try:
            with path.open("rb") as handle:
                if size - offset > LOG_TAIL_BYTES:
                    handle.seek(size - LOG_TAIL_BYTES)
                else:
                    handle.seek(offset)
                chunk = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        cursors[key] = size
        hits = [line.strip() for line in chunk.splitlines() if any(marker in line for marker in ERROR_MARKERS)]
        if hits and offset > 0:
            issues.append(_issue("log:" + path.name[:40], f"New error in {path.name}: {hits[-1][:160]}"))
        elif hits and offset == 0 and size > 0:
            # First sight of a log records the cursor and does not treat history as new.
            continue
    _save_cursors(home, cursors)
    return issues


def check_stuck_runs(home: Path, *, now: float | None = None) -> list[dict[str, str]]:
    stamp = float(now if now is not None else time.time())
    root = home / "swarm-bot" / "run-logs"
    if not root.is_dir():
        return []
    issues: list[dict[str, str]] = []
    for agent_dir in root.iterdir():
        if not agent_dir.is_dir() or is_captain(agent_dir.name):
            continue
        for path in agent_dir.glob("*.json"):
            if path.name == "index.json":
                continue
            payload = _read_json(path)
            if not isinstance(payload, dict):
                continue
            if str(payload.get("status") or "") != "running":
                continue
            started = float(payload.get("_clock") or 0)
            if started <= 0:
                try:
                    started = path.stat().st_mtime
                except OSError:
                    continue
            age = stamp - started
            if age >= STUCK_RUN_SECONDS:
                issues.append(
                    _issue(
                        f"stuck:{agent_dir.name}:{path.stem[:12]}",
                        f"Run {path.stem[:12]} for {agent_dir.name} has been running for {int(age)}s.",
                    )
                )
    return issues


def check_restart_flag(home: Path) -> tuple[list[dict[str, str]], bool, str]:
    path = home / "swarm-bot" / "gateway-restart.json"
    payload = _read_json(path)
    if not isinstance(payload, dict) or not payload.get("needed"):
        return [], False, ""
    reason = str(payload.get("reason") or "Gateway restart is pending operator approval.")
    return [_issue("gateway-restart", reason, "warning")], True, reason


def runpod_busy(home: Path) -> bool:
    activity = _read_json(home / "swarm-bot" / "runpod-activity.json")
    if isinstance(activity, dict):
        for row in activity.values():
            if isinstance(row, dict) and row.get("running"):
                return True
    turns = _read_json(home / "swarm-bot" / "chat-turns.json")
    if isinstance(turns, dict) and turns:
        return True
    return False


def collect_issues(
    home: Path,
    *,
    now: float | None = None,
    runner: Runner | None = None,
    skip_host: bool = False,
) -> tuple[list[dict[str, str]], bool, str]:
    issues: list[dict[str, str]] = []
    issues.extend(check_heartbeat(home, now=now))
    if not skip_host:
        issues.extend(check_docker(runner))
        issues.extend(check_panel_service(runner))
    issues.extend(check_profile_yaml(home))
    issues.extend(check_new_errors(home))
    issues.extend(check_stuck_runs(home, now=now))
    restart_issues, pending, reason = check_restart_flag(home)
    issues.extend(restart_issues)
    if pending and runpod_busy(home):
        issues.append(_issue("restart-held", "Restart is held because a chat turn or RunPod job is active.", "warning"))
    return issues, pending, reason


def overall_status(issues: list[dict[str, str]]) -> str:
    if any(item.get("severity") == "error" for item in issues):
        return "failing"
    if issues:
        return "degraded"
    return "healthy"


def should_invoke_fixer(previous: dict[str, Any], current: dict[str, Any], *, now: float | None = None) -> bool:
    if str(current.get("status") or "") == "healthy":
        return False
    fingerprint = str(current.get("fingerprint") or "")
    handled = str(previous.get("handled_fingerprint") or "")
    handled_at = float(previous.get("handled_at") or 0)
    stamp = float(now if now is not None else time.time())
    if fingerprint and fingerprint == handled and stamp - handled_at < COOLDOWN_SECONDS:
        return False
    if fingerprint and fingerprint == str(previous.get("fingerprint") or "") and stamp - handled_at < COOLDOWN_SECONDS:
        if handled:
            return False
    return True


def run_watchdog(
    home: Path,
    *,
    now: float | None = None,
    runner: Runner | None = None,
    skip_host: bool = False,
    invoke_fixer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stamp = float(now if now is not None else time.time())
    previous = load_status(home)
    issues, pending, reason = collect_issues(home, now=stamp, runner=runner, skip_host=skip_host)
    payload = {
        "status": overall_status(issues),
        "timestamp": previous.get("timestamp"),
        "checked_at": stamp,
        "issues": issues,
        "fingerprint": fingerprint_issues(issues),
        "pending_restart": pending,
        "pending_restart_reason": reason,
        "handled_fingerprint": previous.get("handled_fingerprint") or "",
        "handled_at": previous.get("handled_at") or 0,
    }
    written = write_status(home, payload)
    result = {"status": written, "invoked": False, "fixer": None, "tokens": 0}
    if written["status"] == "healthy":
        return result
    if not should_invoke_fixer(previous, written, now=stamp):
        result["skipped"] = "unchanged"
        return result
    if invoke_fixer is None:
        written["handled_fingerprint"] = written["fingerprint"]
        written["handled_at"] = stamp
        write_status(home, written)
        return result
    fixer = invoke_fixer(written)
    result["invoked"] = True
    result["fixer"] = fixer
    written["handled_fingerprint"] = written["fingerprint"]
    written["handled_at"] = stamp
    write_status(home, written)
    result["status"] = load_status(home)
    return result


def default_home() -> Path:
    return Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
