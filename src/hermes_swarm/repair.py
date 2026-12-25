"""Allowlisted host repair helper for the HERDZ auto-fixer.

The agent container never receives SSH keys, root, or the Docker socket.
Edits take a timestamped backup, validate YAML or Python, and roll back on
failure. Service restarts stay pending until the operator approves them.
"""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from hermes_swarm.health_status import load_status, write_status
from hermes_swarm.hermes_skills import is_captain
from hermes_swarm.watchdog import runpod_busy

ALLOWED_OPS = frozenset(
    {
        "status",
        "backup",
        "validate-yaml",
        "compile",
        "test",
        "apply",
        "restore",
        "request-restart",
        "process-inbox",
    }
)
FORBIDDEN_NAMES = frozenset(
    {
        "herdz-swarm-config.py",
        "id_rsa",
        "id_ed25519",
        "docker.sock",
    }
)
TEST_ALLOWLIST = (
    "tests/test_watchdog.py",
    "tests/test_repair.py",
    "tests/test_prompt_budget.py",
    "tests/test_chat_stream.py",
    "tests/test_health_status.py",
)


class RepairError(ValueError):
    """The repair request is not allowed."""


def deploy_root() -> Path:
    from hermes_swarm.paths import repo_root

    return repo_root()


def backup_root() -> Path:
    return Path(os.environ.get("HERDZ_BACKUP_ROOT", str(deploy_root() / "backups"))).resolve()


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes")).resolve()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _forbidden(path: Path) -> bool:
    text = str(path).lower()
    if "captain-first-mate" in text or "firstmate" in text:
        return True
    if path.name in FORBIDDEN_NAMES:
        return True
    if "10.0.0.30" in text or "163.176.162.7" in text:
        return True
    if path.name.endswith(".pem") or "id_rsa" in path.name or "id_ed25519" in path.name:
        return True
    return False


def allowlisted_roots(home: Path | None = None, root: Path | None = None) -> list[Path]:
    checkout = (root or deploy_root()).resolve()
    data = (home or hermes_home()).resolve()
    return [
        checkout / "src",
        checkout / "web",
        checkout / "profiles",
        checkout / "tests",
        checkout / "deploy" / "oracle",
        data / "profiles",
        data / "config.yaml",
        data / "swarm-bot",
    ]


def resolve_allowed(path: str | Path, *, home: Path | None = None, root: Path | None = None) -> Path:
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = ((root or deploy_root()) / target).resolve()
    else:
        target = target.resolve()
    if _forbidden(target):
        raise RepairError("path is not allowed")
    for base in allowlisted_roots(home, root):
        try:
            resolved_base = base.resolve()
        except OSError:
            continue
        if resolved_base.is_file() or not resolved_base.exists():
            if target == resolved_base:
                return target
            continue
        try:
            target.relative_to(resolved_base)
            return target
        except ValueError:
            continue
    raise RepairError("path is not on the repair allowlist")


def backup_file(path: Path, *, backups: Path | None = None) -> Path:
    folder = (backups or backup_root()) / _stamp()
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / path.name
    if path.is_file():
        shutil.copy2(path, dest)
    else:
        dest.write_text("", encoding="utf-8")
    return dest


def validate_yaml(path: Path) -> Any:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RepairError(f"yaml is invalid: {exc}") from exc
    if loaded is not None and not isinstance(loaded, (dict, list)):
        raise RepairError("yaml is not a mapping or list")
    return loaded


def compile_python(path: Path) -> None:
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        raise RepairError(f"python syntax check failed: {exc.msg}") from exc


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def repair_max_age_seconds() -> int:
    raw = os.environ.get("REPAIR_MAX_AGE_SECONDS", "900").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 900


def request_created_at(request: dict[str, Any], request_path: Path | None = None) -> float:
    for key in ("created_at", "timestamp", "mtime"):
        raw = request.get(key)
        if isinstance(raw, (int, float)) and raw > 0:
            return float(raw)
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            try:
                return float(text)
            except ValueError:
                pass
            try:
                stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
                return stamp.timestamp()
            except ValueError:
                pass
    if request_path is not None and request_path.exists():
        return request_path.stat().st_mtime
    return time.time()


def apply_guard_reason(
    request: dict[str, Any],
    *,
    home: Path | None = None,
    root: Path | None = None,
    request_path: Path | None = None,
    now: float | None = None,
) -> str:
    """Return a reject reason, or empty if the apply request is still fresh."""
    created = request_created_at(request, request_path)
    current = time.time() if now is None else now
    if current - created > repair_max_age_seconds():
        return "expired_request"
    path_text = str(request.get("path") or "")
    if not path_text:
        return ""
    try:
        target = resolve_allowed(path_text, home=home, root=root)
    except RepairError:
        return ""
    if target.is_file() and target.stat().st_mtime > created + 0.001:
        return "target_newer_than_request"
    expected = str(request.get("expected_sha256") or "").strip().lower()
    if expected:
        actual = file_sha256(target)
        if actual != expected:
            return "stale_sha256"
    return ""


def reject_inbox_request(path: Path, reason: str, *, home: Path) -> dict[str, Any]:
    rejected = home / "swarm-bot" / "repair-inbox" / "rejected"
    rejected.mkdir(parents=True, exist_ok=True)
    dest = rejected / path.name
    if dest.exists():
        dest = rejected / f"{path.stem}-{int(time.time() * 1000)}{path.suffix}"
    path.replace(dest)
    return {"ok": False, "rejected": True, "reason": reason, "path": str(dest)}


def apply_text(
    path: Path,
    text: str,
    *,
    home: Path | None = None,
    root: Path | None = None,
    expected_sha256: str = "",
) -> dict[str, Any]:
    target = resolve_allowed(path, home=home, root=root)
    wanted = (expected_sha256 or "").strip().lower()
    if wanted and file_sha256(target) != wanted:
        raise RepairError("stale_sha256")
    backup = backup_file(target)
    previous = target.read_text(encoding="utf-8") if target.is_file() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    try:
        if target.suffix in {".yaml", ".yml"}:
            validate_yaml(target)
        elif target.suffix == ".py":
            compile_python(target)
    except RepairError:
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(previous, encoding="utf-8")
        raise
    return {"ok": True, "path": str(target), "backup": str(backup)}


def restore_backup(path: Path, backup: Path, *, home: Path | None = None, root: Path | None = None) -> dict[str, Any]:
    target = resolve_allowed(path, home=home, root=root)
    source = Path(backup).resolve()
    allowed_backup = backup_root().resolve()
    try:
        source.relative_to(allowed_backup)
    except ValueError as exc:
        raise RepairError("backup is outside the backup directory") from exc
    if not source.is_file():
        raise RepairError("backup file is missing")
    shutil.copy2(source, target)
    return {"ok": True, "path": str(target), "restored": str(source)}


def run_allowed_tests(names: list[str] | None = None, *, root: Path | None = None) -> dict[str, Any]:
    checkout = root or deploy_root()
    chosen = []
    for name in names or list(TEST_ALLOWLIST[:2]):
        rel = str(name).lstrip("./")
        if rel not in TEST_ALLOWLIST:
            raise RepairError("test path is not allowlisted")
        chosen.append(rel)
    completed = subprocess.run(
        ["python3", "-m", "pytest", "-q", *chosen],
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return {
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "output": ((completed.stdout or "") + (completed.stderr or ""))[-2000:],
    }


def request_restart(home: Path, reason: str, *, service: str = "hermes-swarm-bot") -> dict[str, Any]:
    if service not in {"hermes-swarm-bot", "gateway"}:
        raise RepairError("restart target is not allowlisted")
    busy = runpod_busy(home)
    payload = load_status(home)
    note = reason.strip() or f"{service} restart needs operator approval."
    if busy:
        note = note + " Restart is held while a chat turn or RunPod job is active."
    payload["pending_restart"] = True
    payload["pending_restart_reason"] = note[:240]
    if payload.get("status") == "healthy":
        payload["status"] = "degraded"
    issues = list(payload.get("issues") or [])
    issues.append({"id": "pending-restart", "severity": "warning", "summary": note[:240]})
    payload["issues"] = issues
    write_status(home, payload)
    flag = home / "swarm-bot" / "gateway-restart.json"
    if service == "gateway":
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(json.dumps({"needed": True, "reason": note[:240]}) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "restarted": False,
        "pending_restart": True,
        "held": busy,
        "reason": note[:240],
    }


def process_inbox(home: Path, *, root: Path | None = None) -> list[dict[str, Any]]:
    inbox = home / "swarm-bot" / "repair-inbox"
    done = home / "swarm-bot" / "repair-done"
    if not inbox.is_dir():
        return []
    done.mkdir(parents=True, exist_ok=True)
    (inbox / "rejected").mkdir(parents=True, exist_ok=True)
    results = []
    for path in sorted(inbox.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"op": ""}
        request = payload if isinstance(payload, dict) else {}
        if str(request.get("op") or "") == "apply":
            reason = apply_guard_reason(request, home=home, root=root, request_path=path)
            if reason:
                results.append(reject_inbox_request(path, reason, home=home))
                continue
        try:
            result = dispatch(request, home=home, root=root)
        except RepairError as exc:
            result = {"ok": False, "error": str(exc)}
            if str(exc) in {"stale_sha256", "target_newer_than_request", "expired_request"}:
                results.append(reject_inbox_request(path, str(exc), home=home))
                continue
        results.append(result)
        path.replace(done / path.name)
    return results


def dispatch(request: dict[str, Any], *, home: Path | None = None, root: Path | None = None) -> dict[str, Any]:
    op = str(request.get("op") or "").strip()
    if op not in ALLOWED_OPS:
        raise RepairError("operation is not allowlisted")
    data_home = home or hermes_home()
    checkout = root or deploy_root()
    if op == "status":
        return {"ok": True, "health": load_status(data_home)}
    if op == "backup":
        target = resolve_allowed(str(request.get("path") or ""), home=data_home, root=checkout)
        return {"ok": True, "backup": str(backup_file(target))}
    if op == "validate-yaml":
        target = resolve_allowed(str(request.get("path") or ""), home=data_home, root=checkout)
        validate_yaml(target)
        return {"ok": True, "path": str(target)}
    if op == "compile":
        target = resolve_allowed(str(request.get("path") or ""), home=data_home, root=checkout)
        compile_python(target)
        return {"ok": True, "path": str(target)}
    if op == "test":
        names = request.get("tests") if isinstance(request.get("tests"), list) else None
        return run_allowed_tests([str(item) for item in names] if names else None, root=checkout)
    if op == "apply":
        reason = apply_guard_reason(request, home=data_home, root=checkout)
        if reason:
            raise RepairError(reason)
        return apply_text(
            Path(str(request.get("path") or "")),
            str(request.get("text") or ""),
            home=data_home,
            root=checkout,
            expected_sha256=str(request.get("expected_sha256") or ""),
        )
    if op == "restore":
        return restore_backup(
            Path(str(request.get("path") or "")),
            Path(str(request.get("backup") or "")),
            home=data_home,
            root=checkout,
        )
    if op == "request-restart":
        return request_restart(data_home, str(request.get("reason") or ""), service=str(request.get("service") or "hermes-swarm-bot"))
    if op == "process-inbox":
        return {"ok": True, "results": process_inbox(data_home, root=checkout)}
    raise RepairError("operation is not allowlisted")


def autofix_from_health(home: Path, health: dict[str, Any], *, root: Path | None = None, ask=None) -> dict[str, Any]:
    """Repair what can be done without a model, then optionally ask developer."""
    report: dict[str, Any] = {"deterministic": [], "asked": False, "tokens": 0}
    report["deterministic"] = process_inbox(home, root=root)
    yaml_issues = [item for item in (health.get("issues") or []) if str(item.get("id") or "").startswith("yaml:")]
    for item in yaml_issues:
        name = str(item.get("id") or "").split(":", 1)[-1]
        if is_captain(name):
            continue
        path = home / "config.yaml" if name == "general" else home / "profiles" / name / "config.yaml"
        latest = _latest_backup_for(path.name)
        if latest is None:
            continue
        try:
            resolve_allowed(path, home=home, root=root)
            restore_backup(path, latest, home=home, root=root)
            validate_yaml(path)
            report["deterministic"].append({"ok": True, "restored": str(path)})
        except RepairError as exc:
            report["deterministic"].append({"ok": False, "error": str(exc)})
    if health.get("pending_restart"):
        report["deterministic"].append(request_restart(home, str(health.get("pending_restart_reason") or "")))
    if ask is None:
        return report
    summary = {
        "status": health.get("status"),
        "issues": health.get("issues") or [],
        "fingerprint": health.get("fingerprint"),
        "pending_restart": bool(health.get("pending_restart")),
        "pending_restart_reason": health.get("pending_restart_reason") or "",
    }
    prompt = (
        "HERDZ auto-fixer: repair only from this compact health summary. "
        "Do not request raw logs. Use the host repair helper allowlist. "
        "Do not restart hermes-swarm-bot or the gateway; record a pending restart instead.\n\n"
        + json.dumps(summary, indent=2)
    )
    ask(prompt)
    report["asked"] = True
    return report


def _latest_backup_for(filename: str) -> Path | None:
    root = backup_root()
    if not root.is_dir():
        return None
    found: list[Path] = []
    for folder in root.iterdir():
        candidate = folder / filename
        if candidate.is_file():
            found.append(candidate)
    if not found:
        return None
    found.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return found[0]


def inbox_request(home: Path, payload: dict[str, Any]) -> Path:
    folder = home / "swarm-bot" / "repair-inbox"
    folder.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    if str(body.get("op") or "") == "apply":
        body.setdefault("created_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        target_text = str(body.get("path") or "")
        if target_text and not body.get("expected_sha256"):
            try:
                target = resolve_allowed(target_text, home=home)
                body["expected_sha256"] = file_sha256(target)
            except RepairError:
                body["expected_sha256"] = ""
    path = folder / f"{int(time.time() * 1000)}.json"
    path.write_text(json.dumps(body) + "\n", encoding="utf-8")
    return path
