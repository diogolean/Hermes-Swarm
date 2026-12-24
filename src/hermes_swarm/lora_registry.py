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
            rows = [identity_view(row) for row in data if isinstance(row, dict)]
    if not rows:
        rows = [identity_view(item) for item in DEFAULTS]
        save_loras(home, rows)
    return rows


def save_loras(home: Path, rows: list[dict]) -> None:
    """Write loras.json atomically (temp file + rename) so readers never see a partial file."""
    path = registry_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(rows, indent=2) + chr(10), encoding="utf-8")
    tmp.chmod(0o640)
    try:
        os.chown(tmp, 10000, 10000)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        path.chmod(0o640)
    except OSError:
        pass


def identity_view(row: dict) -> dict:
    """Return a copy of a LoRA row with identity_prompt / inject_identity defaults filled in."""
    out = dict(row)
    prompt = str(out.get("identity_prompt") or "")
    out["identity_prompt"] = prompt
    if "inject_identity" in out and out.get("inject_identity") is not None:
        out["inject_identity"] = bool(out.get("inject_identity"))
    else:
        out["inject_identity"] = bool(prompt.strip())
    return out


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def update_lora_identity(
    home: Path,
    lora_id: str,
    *,
    identity_prompt: str | None = None,
    inject_identity: bool | None = None,
) -> dict:
    """Update one LoRA's identity prompt / toggle in loras.json (atomic). Returns the updated row."""
    needle = str(lora_id or "").strip().lower()
    rows = load_loras(home)
    index = next((i for i, item in enumerate(rows) if str(item.get("id") or "").lower() == needle), None)
    if index is None:
        raise LoraError("LoRA not found")
    row = identity_view(rows[index])
    if identity_prompt is not None:
        if not isinstance(identity_prompt, str):
            raise LoraError("identity_prompt must be text")
        text = identity_prompt.strip()
        if len(text) > 2000:
            raise LoraError("identity_prompt is too long (max 2000 characters)")
        row["identity_prompt"] = text
    if inject_identity is not None:
        row["inject_identity"] = _as_bool(inject_identity)
    rows[index] = row
    save_loras(home, rows)
    return dict(row)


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
