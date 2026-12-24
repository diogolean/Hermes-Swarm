"""Automatic Google Drive upload for RunPod generated images and videos.

Uses HERDZ encrypted Google Drive OAuth tokens (never logs or exposes secrets).
Folder tree:
  RunPod / Assets / Models / <ModelName> / <Images|Videos> / <YYYY-MM>
  RunPod / Assets / Reference / <Images|Videos> / <YYYY-MM>
  RunPod / Assets / Other / <Images|Videos> / <YYYY-MM>
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink"
DRIVE_TOKEN_URL = "https://oauth2.googleapis.com/token"
MANIFEST_NAME = "drive-uploaded.json"

# Pinned Drive folder ids (official folders). The old duplicate "RunPod" root
# 16nLb04oS-BHJzjwaAZRLo3NvhcY1rU2Z must never be used again.
RUNPOD_ROOT_ID = "1wfDSvU12JXPNcPD2wN7i8e56ndm4Zykp"
CIVITAI_ROOT_ID = "1tRfDY6_I2Y3gNED7d1ffSZhCQ_BF5aE_"

DEFAULT_FOLDER_IDS = {
    "RunPod": RUNPOD_ROOT_ID,
    "RunPod/Assets": "1WQ9usOrPoaouwAx4uWOs395HHyWC5vAV",
    "RunPod/Assets/Models": "1Z1YIiE6FbAci77EobY4TeMJML4xdcRXj",
    "RunPod/Assets/Models/Nerd Greta": "1s1839U_eRbFqGpG2gOFnz-N4wrHHFlv9",
    "RunPod/Assets/Models/Nerd Greta/Images": "1wsvB7IY_lCL6jD785UVPoZDCjIneyGAA",
    "RunPod/Assets/Models/Nerd Greta/Images/2026-12": "1lIPbiJCKveBSx_HTwEWANnMR1mLpi0Wk",
    "RunPod/Assets/Models/Nerd Greta/Videos": "1zNLrd6GjYOQ-_IWzWy4S_t6dbFXKEt_4",
    "RunPod/Assets/Models/Nerd Greta/Videos/2026-12": "1HkThZywiXRHTVdxaPutRJuQzxyxUqLC5",
    "RunPod/Assets/Reference": "1V-qDNeNLP5bvx0yOEuag9ED2NEQ16svO",
    "RunPod/Assets/Reference/Images": "1oRkOa0cCkwI7usR-zZm96xqL2cqmdw5L",
    "RunPod/Assets/Reference/Images/2026-12": "18YBbG6YctTSMmR0vNLzEPbS_CatN0c-3",
    "RunPod/Assets/Other": "1ViZqBkhPM4Ckj3zOfSuJVB9a64vUiGGr",
    "RunPod/Assets/Other/Images": "1JGwU6GtvTO2iT3yrw4jX_bvZIfFBUYrd",
    "RunPod/Assets/Other/Images/2026-12": "1KLy7GLzFxkHTN7-5sQkHF_N0BIuwsOU1",
    "RunPod/Assets/Other/Videos": "1C7YYnkPIpWthzp8Il4C14ZYFMz0_fVki",
    "RunPod/Assets/Other/Videos/2026-12": "1GpIPB2bMPjcI_0PrdlMK1TRcM3HKtudm",
    "Civitai": CIVITAI_ROOT_ID,
    "Civitai/Assets": "163t4rpET-kjZMy3geLZxRTa8WC62U2ks",
    "Civitai/Assets/Models": "1eyQz5Ovo_ltguKLT2dhB7KFMMyl-1el9",
    "Civitai/Assets/Models/Nerd Greta": "12lVeXv7HeObfFSsBy5XknKWc3sphlyrc",
    "Civitai/Assets/Models/Nerd Greta/Images": "1JetrEcOeKAMOLLIRTtT6KS8TKlG-gFzK",
    "Civitai/Assets/Models/Nerd Greta/Images/2026-12": "1PWueIIVzw_gfCybO9KnyA6hEomgFJJvY",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(home: Path) -> dict:
    p = Path(home) / "swarm-bot" / MANIFEST_NAME
    if not p.is_file():
        return {"by_hash": {}, "folders": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("by_hash", {})
            data.setdefault("folders", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"by_hash": {}, "folders": {}}


def _save_manifest(home: Path, data: dict) -> None:
    p = Path(home) / "swarm-bot" / MANIFEST_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def _get_drive_access_token(home: Path, opener) -> str:
    """Read a valid encrypted Drive OAuth token from HERDZ multi-account Drive storage."""
    try:
        from hermes_swarm.gmail_connect import _sync_legacy_account, load_google_accounts
        from hermes_swarm.oauth_dcr import TokenStore

        store = TokenStore(Path(home) / "secrets" / "connection-tokens.bin")
        multi = load_google_accounts(store, "drive")
    except Exception:
        return ""
    items = [row for row in (multi.get("items") or []) if isinstance(row, dict) and "drive" in str(row.get("scope") or "")]
    if not items:
        return ""
    default_id = str(multi.get("default_id") or "").strip().lower()
    ordered = sorted(items, key=lambda r: 0 if str(r.get("id") or "").lower() == default_id else 1)
    try:
        from hermes_swarm.bot_ui import secret_from_env_file  # type: ignore
    except Exception:
        secret_from_env_file = None
    cid = (os.environ.get("HERDZ_GOOGLE_CLIENT_ID") or "").strip()
    csec = (os.environ.get("HERDZ_GOOGLE_CLIENT_SECRET") or "").strip()
    if (not cid or not csec) and secret_from_env_file is not None:
        try:
            cid = cid or str(secret_from_env_file("HERDZ_GOOGLE_CLIENT_ID", Path(home) / ".env") or "").strip()
            csec = csec or str(secret_from_env_file("HERDZ_GOOGLE_CLIENT_SECRET", Path(home) / ".env") or "").strip()
        except Exception:
            pass
    for bundle in ordered:
        if bundle.get("needs_reconnect"):
            continue
        access = str(bundle.get("access_token") or "").strip()
        refresh = str(bundle.get("refresh_token") or "").strip()
        if int(bundle.get("expires_at") or 0) > time.time() + 120 and access:
            return access
        if not refresh:
            if access:
                return access
            continue
        if not cid or not csec:
            if access:
                return access
            continue
        try:
            req = urllib.request.Request(
                DRIVE_TOKEN_URL,
                data=urllib.parse.urlencode(
                    {"client_id": cid, "client_secret": csec, "refresh_token": refresh, "grant_type": "refresh_token"}
                ).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with opener(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if payload.get("access_token"):
                access = str(payload["access_token"]).strip()
                bundle.update({"access_token": access, "expires_at": int(time.time()) + int(payload.get("expires_in") or 3600)})
                try:
                    store.put("accounts:drive", multi)
                    _sync_legacy_account(store, "drive", multi)
                except Exception:
                    pass
                return access
        except Exception:
            if access:
                return access
    return ""

def _drive_json(opener, token: str, url: str, *, method: str = "GET", body: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _ensure_folder(opener, token: str, manifest: dict, path_key: str, name: str, parent_id: str) -> str:
    pinned = DEFAULT_FOLDER_IDS.get(path_key)
    if pinned:
        manifest["folders"][path_key] = pinned
        return pinned
    cached = manifest["folders"].get(path_key)
    if cached:
        return cached
    escaped = name.replace("'", "\\'")
    q = (
        f"name = '{escaped}' "
        f"and '{parent_id}' in parents "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    url = f"{DRIVE_API}/files?q={urllib.parse.quote(q)}&fields=files(id,name)&pageSize=5"
    found = _drive_json(opener, token, url).get("files") or []
    if found:
        fid = str(found[0]["id"])
        manifest["folders"][path_key] = fid
        return fid
    created = _drive_json(
        opener,
        token,
        f"{DRIVE_API}/files?fields=id,name",
        method="POST",
        body={
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
    )
    fid = str(created["id"])
    manifest["folders"][path_key] = fid
    return fid


def _resolve_target_folder(opener, token: str, manifest: dict, *, category: str, model_name: str, media_kind: str, month: str, root: str = "RunPod") -> str:
    root = "Civitai" if root == "Civitai" else "RunPod"
    runpod_id = _ensure_folder(opener, token, manifest, root, root, "root")
    assets_id = _ensure_folder(opener, token, manifest, f"{root}/Assets", "Assets", runpod_id)
    kind_dir = "Videos" if media_kind == "video" else "Images"
    if category == "models" and model_name:
        models_id = _ensure_folder(opener, token, manifest, f"{root}/Assets/Models", "Models", assets_id)
        safe_model = model_name.strip() or "Unknown"
        m_key = f"{root}/Assets/Models/{safe_model}"
        m_id = _ensure_folder(opener, token, manifest, m_key, safe_model, models_id)
        k_id = _ensure_folder(opener, token, manifest, f"{m_key}/{kind_dir}", kind_dir, m_id)
        return _ensure_folder(opener, token, manifest, f"{m_key}/{kind_dir}/{month}", month, k_id)
    cat_name = "Reference" if category == "reference" else "Other"
    c_key = f"{root}/Assets/{cat_name}"
    c_id = _ensure_folder(opener, token, manifest, c_key, cat_name, assets_id)
    k_id = _ensure_folder(opener, token, manifest, f"{c_key}/{kind_dir}", kind_dir, c_id)
    return _ensure_folder(opener, token, manifest, f"{c_key}/{kind_dir}/{month}", month, k_id)


def upload_media_to_drive(
    home: Path,
    local_path: Path,
    *,
    opener=None,
    category: str = "models",
    model_name: str = "",
    media_kind: str = "image",
    month: str = "",
    root: str = "RunPod",
) -> dict:
    """Upload one generated file to Google Drive. Never raises on missing auth."""
    opener = opener or urllib.request.urlopen
    path = Path(local_path)
    if not path.is_file():
        return {"ok": False, "status": "missing_file"}
    token = _get_drive_access_token(Path(home), opener)
    if not token:
        return {"ok": False, "status": "auth_required", "detail": "Google Drive OAuth not yet authorized in HERDZ Connections."}
    manifest = _load_manifest(Path(home))
    root = "Civitai" if root == "Civitai" else "RunPod"
    digest = _sha256_file(path)
    hash_key = digest if root == "RunPod" else f"{root}:{digest}"
    if hash_key in manifest["by_hash"]:
        row = manifest["by_hash"][hash_key]
        return {"ok": True, "status": "already_uploaded", "file_id": row.get("id", ""), "link": row.get("link", "")}
    month_str = month or date.today().strftime("%Y-%m")
    try:
        folder_id = _resolve_target_folder(
            opener, token, manifest,
            category=category, model_name=model_name, media_kind=media_kind, month=month_str, root=root,
        )
        mime = mimetypes.guess_type(path.name)[0] or ("video/mp4" if media_kind == "video" else "image/png")
        meta = json.dumps({"name": path.name, "parents": [folder_id]}).encode("utf-8")
        raw = path.read_bytes()
        boundary = "herdz-drive-boundary-7f3a91"
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
            + meta
            + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
            + raw
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        req = urllib.request.Request(
            DRIVE_UPLOAD,
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            method="POST",
        )
        with opener(req, timeout=120) as resp:
            created = json.loads(resp.read().decode("utf-8", "replace"))
        file_id = str(created.get("id") or "")
        if not file_id:
            return {"ok": False, "status": "upload_failed"}
        link = str(created.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view")
        manifest["by_hash"][hash_key] = {"id": file_id, "name": path.name, "link": link, "month": month_str}
        _save_manifest(Path(home), manifest)
        return {"ok": True, "status": "uploaded", "file_id": file_id, "link": link}
    except Exception as exc:
        return {"ok": False, "status": "error", "detail": str(exc)[:160]}
