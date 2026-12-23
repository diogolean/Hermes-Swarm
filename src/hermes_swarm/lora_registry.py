"""LoRA registry and SSH sync to a RunPod ComfyUI loras directory."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from hermes_swarm.link_store import granted_ssh

DEFAULTS = (
    {
        "id": "sophie",
        "name": "Sophie Bennet",
        "trigger": "Sophie Bennet, perfection style",
        "base": "sdxl",
        "workflow": "Sophie Bennet - FINAL atual",
        "filename": "sophie_bennet.safetensors",
        "urn": "",
        "status": "pending",
        "active": True,
    },
    {
        "id": "greta",
        "name": "Nerd Greta",
        "trigger": "Nerd Greta",
        "base": "z-image-turbo",
        "workflow": "Z-Image Turbo",
        "filename": "nerd_greta.safetensors",
        "urn": "urn:air:zimageturbo:lora:civitai:3069343@3495582",
        "status": "pending",
        "active": True,
    },
)
_ID = re.compile(r"^[a-z][a-z0-9-]{0,40}$")


class LoraError(ValueError):
    """A public LoRA registry failure."""


def registry_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "loras.json"


def lora_dir(home: Path) -> Path:
    return Path(home) / "loras"


def load_loras(home: Path) -> list[dict]:
    path = registry_path(home)
    rows: list[dict] = []
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = []
        if isinstance(data, list):
            rows = [row for row in data if isinstance(row, dict)]
    if not rows:
        rows = [dict(item) for item in DEFAULTS]
        save_loras(home, rows)
    return rows


def save_loras(home: Path, rows: list[dict]) -> None:
    path = registry_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o640)
    try:
        os.chown(path, 10000, 10000)
    except OSError:
        pass


def find_lora(home: Path, name: str) -> dict | None:
    needle = (name or "").strip().lower()
    for row in load_loras(home):
        if needle in {str(row.get("id") or "").lower(), str(row.get("name") or "").lower()}:
            return row
        if needle and needle in str(row.get("name") or "").lower():
            return row
    return None


def upsert_lora(home: Path, payload: dict) -> dict:
    ident = str(payload.get("id") or payload.get("name") or "").strip().lower()
    ident = re.sub(r"[^a-z0-9]+", "-", ident).strip("-")
    if not _ID.fullmatch(ident):
        raise LoraError("name must be a short id")
    rows = load_loras(home)
    row = next((item for item in rows if item.get("id") == ident), None) or {"id": ident, "status": "pending", "active": False}
    for key in ("name", "trigger", "base", "workflow", "filename", "urn"):
        if payload.get(key) not in (None, ""):
            row[key] = str(payload.get(key)).strip()[:200]
    row.setdefault("filename", f"{ident}.safetensors")
    row.setdefault("status", "pending")
    if "active" in payload:
        row["active"] = bool(payload.get("active"))
    rows = [item for item in rows if item.get("id") != ident] + [row]
    save_loras(home, rows)
    return row


def save_upload(home: Path, filename: str, source) -> Path:
    """Stream an uploaded safetensors file to disk."""
    name = Path(filename or "").name
    if not name.endswith(".safetensors") or name != Path(name).name or ".." in name:
        raise LoraError("upload a .safetensors file")
    folder = lora_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    with target.open("wb") as handle:
        shutil.copyfileobj(source, handle, length=1024 * 1024)
    target.chmod(0o640)
    return target


def sync_lora(home: Path, row: dict, agent: str, *, runner=None, pod_running: bool = True) -> dict:
    local = lora_dir(home) / str(row.get("filename") or "")
    if not pod_running or not local.is_file():
        row["status"] = "pending"
        _replace(home, row)
        return row
    ssh = granted_ssh(home, agent)
    if ssh is None:
        row["status"] = "pending"
        _replace(home, row)
        return row
    if not str(ssh.get("host") or "").strip() or not str(ssh.get("username") or "").strip():
        try:
            import urllib.request

            from hermes_swarm.runpod_gen import resolve_ssh

            ssh = resolve_ssh(home, agent, opener=urllib.request.urlopen)
        except Exception:
            row["status"] = "pending"
            _replace(home, row)
            return row
    remote = str(ssh.get("loras_dir") or "/workspace/ComfyUI/models/loras").rstrip("/") + "/" + local.name
    try:
        _scp(ssh, local, remote, runner=runner)
        row["status"] = "synced"
    except Exception:
        row["status"] = "error"
    _replace(home, row)
    return row


def sync_pending(home: Path, agent: str, *, runner=None, pod_running: bool = True) -> list[dict]:
    updated = []
    for row in load_loras(home):
        if row.get("status") == "pending":
            updated.append(sync_lora(home, dict(row), agent, runner=runner, pod_running=pod_running))
    return updated


def _replace(home: Path, row: dict) -> None:
    rows = [row if item.get("id") == row.get("id") else item for item in load_loras(home)]
    save_loras(home, rows)


def _scp(ssh: dict, local: Path, remote: str, *, runner=None) -> None:
    import subprocess
    import tempfile

    run = runner or subprocess.run
    key_path = ""
    try:
        argv = ["scp", "-P", str(int(ssh.get("port") or 22)), "-o", "StrictHostKeyChecking=accept-new"]
        if ssh.get("private_key"):
            handle = tempfile.NamedTemporaryFile("w", delete=False)
            from hermes_swarm.link_store import normalize_ssh_private_key

            handle.write(normalize_ssh_private_key(str(ssh.get("private_key"))))
            handle.close()
            key_path = handle.name
            os.chmod(key_path, 0o600)
            argv.extend(["-i", key_path])
        argv.extend([str(local), f"{ssh.get('username')}@{ssh.get('host')}:{remote}"])
        completed = run(argv, check=False, capture_output=True, text=True)
        if getattr(completed, "returncode", 1) != 0:
            raise LoraError("LoRA sync failed")
    finally:
        if key_path:
            try:
                os.unlink(key_path)
            except OSError:
                pass
