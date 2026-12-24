"""Prepare Google Drive upload (rclone) on the RunPod pod from HERDZ.

HERDZ keeps the Drive authorization. This module builds an rclone config for a
remote named ``gdrive`` from the Drive grant saved by the HERDZ Connections
Drive flow, and installs it plus ``sync_to_gdrive.sh`` on the pod over the SSH
connection already granted to the agent.

Secrets are never printed, logged, or returned. Results only carry booleans
and short status words.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path

REMOTE_NAME = "gdrive"
POD_SCRIPT = "/workspace/sync_to_gdrive.sh"
POD_CONF = "/root/.config/rclone/rclone.conf"
SCOPE = "https://www.googleapis.com/auth/drive.file"


class RcloneSetupError(ValueError):
    """A public setup failure. The message has no secret."""


def _store(home: Path):
    from hermes_swarm.oauth_dcr import TokenStore

    return TokenStore(Path(home) / "secrets" / "connection-tokens.bin")


def drive_grant_status(home: Path) -> dict:
    """Report whether HERDZ holds a Drive grant. Never returns token values."""
    try:
        bundle = _store(home).get("account:drive") or {}
    except Exception:
        return {"authorized": False, "reason": "token_store_unreadable", "has_refresh_token": False, "email": ""}
    scope_ok = "drive" in str(bundle.get("scope") or "")
    authorized = scope_ok and bool(bundle.get("refresh_token") or bundle.get("access_token"))
    return {
        "authorized": authorized,
        "reason": "" if authorized else "drive_not_authorized",
        "has_refresh_token": bool(bundle.get("refresh_token")),
        "email": str(bundle.get("email") or "") if authorized else "",
    }


def _client_pair(home: Path) -> tuple[str, str]:
    cid = (os.environ.get("HERDZ_GOOGLE_CLIENT_ID") or "").strip()
    csec = (os.environ.get("HERDZ_GOOGLE_CLIENT_SECRET") or "").strip()
    if not cid or not csec:
        try:
            from hermes_swarm.bot_ui import secret_from_env_file

            cid = cid or str(secret_from_env_file("HERDZ_GOOGLE_CLIENT_ID", Path(home) / ".env") or "").strip()
            csec = csec or str(secret_from_env_file("HERDZ_GOOGLE_CLIENT_SECRET", Path(home) / ".env") or "").strip()
        except Exception:
            pass
    return cid, csec


def build_rclone_config(home: Path) -> str:
    """Return rclone.conf text for remote ``gdrive``. Contains secrets: never print it."""
    try:
        bundle = _store(home).get("account:drive") or {}
    except Exception as exc:
        raise RcloneSetupError("token store unreadable") from exc
    if "drive" not in str(bundle.get("scope") or "") or not (bundle.get("refresh_token") or bundle.get("access_token")):
        raise RcloneSetupError("Google Drive is not authorized in HERDZ Connections")
    expires_at = int(bundle.get("expires_at") or 0)
    expiry = datetime.fromtimestamp(expires_at or int(time.time()), tz=timezone.utc).isoformat()
    token = {
        "access_token": str(bundle.get("access_token") or ""),
        "token_type": "Bearer",
        "refresh_token": str(bundle.get("refresh_token") or ""),
        "expiry": expiry,
    }
    lines = [f"[{REMOTE_NAME}]", "type = drive", f"scope = {SCOPE}"]
    cid, csec = _client_pair(home)
    if cid and csec:
        lines += [f"client_id = {cid}", f"client_secret = {csec}"]
    lines.append("token = " + json.dumps(token, separators=(",", ":")))
    return "\n".join(lines) + "\n"


def _script_path() -> Path:
    root = Path(os.environ.get("HERMES_SWARM_ROOT", "/home/ubuntu/hermes-deploy"))
    return root / "runpod-serverless" / "sync_to_gdrive.sh"


def setup_plan(home: Path) -> dict:
    """What HERDZ would install on the pod. Safe to show."""
    status = drive_grant_status(home)
    return {
        "drive": status,
        "remote": REMOTE_NAME + ":",
        "pod_config": POD_CONF,
        "pod_script": POD_SCRIPT,
        "local_script_present": _script_path().is_file(),
        "ready_to_install": bool(status["authorized"]) and _script_path().is_file(),
    }


def _remote_command(conf_b64: str, script_b64: str) -> str:
    conf = shlex.quote(POD_CONF)
    script = shlex.quote(POD_SCRIPT)
    return (
        "set -e; umask 077; "
        "command -v rclone >/dev/null 2>&1 || { echo RCLONE_MISSING; exit 3; }; "
        f"mkdir -p {shlex.quote(str(Path(POD_CONF).parent))}; "
        f"printf %s {shlex.quote(conf_b64)} | base64 -d > {conf}.new; chmod 600 {conf}.new; mv {conf}.new {conf}; "
        f"printf %s {shlex.quote(script_b64)} | base64 -d > {script}; chmod 700 {script}; "
        f"if rclone listremotes --config {conf} | grep -q '^{REMOTE_NAME}:$'; then echo REMOTE_OK; else echo REMOTE_MISSING; fi"
    )


def configure_pod_rclone(home: Path, agent: str = "runpod-expert", *, ssh_runner=None, opener=None, dry_run: bool = True) -> dict:
    """Install rclone Drive config and sync script on the pod.

    dry_run=True (default) only reports readiness and contacts nothing.
    Requires the pod to be running with SSH reachable. Never starts the pod.
    """
    plan = setup_plan(home)
    if dry_run:
        return {"ok": plan["ready_to_install"], "dry_run": True, **plan}
    if not plan["drive"]["authorized"]:
        return {"ok": False, "dry_run": False, "status": "drive_not_authorized", **plan}
    if not plan["local_script_present"]:
        return {"ok": False, "dry_run": False, "status": "sync_script_missing", **plan}
    conf = build_rclone_config(home)
    script = _script_path().read_bytes()
    command = _remote_command(base64.b64encode(conf.encode()).decode(), base64.b64encode(script).decode())
    from hermes_swarm.runpod_gen import RunPodError, ssh_exec

    try:
        output = ssh_exec(home, agent, command, runner=ssh_runner, opener=opener)
    except RunPodError as exc:
        return {"ok": False, "dry_run": False, "status": "ssh_failed", "detail": str(exc)[:120]}
    ok = "REMOTE_OK" in output
    status = "installed" if ok else ("rclone_missing" if "RCLONE_MISSING" in output else "remote_not_listed")
    return {"ok": ok, "dry_run": False, "status": status}


if __name__ == "__main__":
    import sys

    home = Path(os.environ.get("HERMES_SWARM_HOME", "/srv/hermes"))
    args = sys.argv[1:]
    if args[:1] == ["--apply"]:
        print(json.dumps(configure_pod_rclone(home, dry_run=False)))
    else:
        print(json.dumps(configure_pod_rclone(home, dry_run=True)))
