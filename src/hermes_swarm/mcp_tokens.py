"""Bearer tokens for the HERDZ MCP hub and captain connectors.

The plaintext token is returned once at creation. Storage keeps a SHA-256
hash, a short prefix, a name, and a scope. Revoked rows stay so the panel
can show that the credential is dead.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from hermes_swarm.bot_agents import _give_to_bot_owner

_SCOPES = {"readonly", "full"}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.@-]{0,40}\Z")
_TOKEN_TEXT = re.compile(r"herdz_[A-Za-z0-9_\-]{6,}")
_MAX_TOKENS = 50


def scrub(text: str) -> str:
    return _TOKEN_TEXT.sub("herdz_[redacted]", text or "")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_scope(scope: str) -> str:
    text = (scope or "").strip().lower().replace("_", "-")
    if text in {"read-only", "readonly"}:
        return "readonly"
    if text == "full":
        return "full"
    raise ValueError("scope must be read-only or full")


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def create(self, name: str, scope: str) -> dict:
        label = (name or "").strip()
        if not _NAME.fullmatch(label):
            raise ValueError("token name must be 1-41 letters, numbers, spaces, or ._-@")
        chosen = normalize_scope(scope)
        plaintext = "herdz_" + secrets.token_urlsafe(32)
        record = {
            "id": "tok_" + secrets.token_hex(4),
            "name": label,
            "scope": chosen,
            "prefix": plaintext[:12],
            "hash": hashlib.sha256(plaintext.encode()).hexdigest(),
            "created_at": _now(),
            "revoked_at": "",
        }
        with self._lock:
            payload = self._read()
            rows = payload["tokens"]
            active = [row for row in rows if not row.get("revoked_at")]
            if len(active) >= _MAX_TOKENS:
                raise ValueError("too many tokens; revoke one first")
            if any(row.get("name") == label and not row.get("revoked_at") for row in rows):
                raise ValueError("a token with that name already exists")
            rows.append(record)
            self._write(payload)
        shown = _public(record)
        shown["token"] = plaintext
        return shown

    def list_public(self) -> list[dict]:
        with self._lock:
            rows = self._read()["tokens"]
        return [_public(row) for row in rows]

    def revoke(self, token_id: str) -> None:
        with self._lock:
            payload = self._read()
            found = False
            for row in payload["tokens"]:
                if row.get("id") == token_id:
                    row["revoked_at"] = row.get("revoked_at") or _now()
                    found = True
                    break
            if not found:
                raise ValueError("token not found")
            self._write(payload)

    def authenticate(self, token: str) -> dict | None:
        presented = (token or "").strip()
        if not presented.startswith("herdz_") or len(presented) < 20:
            return None
        digest = hashlib.sha256(presented.encode()).hexdigest()
        with self._lock:
            for row in self._read()["tokens"]:
                if row.get("revoked_at"):
                    continue
                stored = str(row.get("hash") or "")
                if len(stored) == len(digest) and hmac.compare_digest(stored, digest):
                    return _public(row)
        return None

    def _read(self) -> dict:
        if not self.path.is_file():
            return {"tokens": []}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"tokens": []}
        rows = loaded.get("tokens") if isinstance(loaded, dict) else None
        if not isinstance(rows, list):
            return {"tokens": []}
        clean = [row for row in rows if isinstance(row, dict) and row.get("id") and row.get("hash")]
        return {"tokens": clean}

    def _write(self, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)
        os.chmod(self.path, 0o600)
        try:
            _give_to_bot_owner(self.path)
        except OSError:
            pass


def _public(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "scope": str(row.get("scope") or ""),
        "prefix": str(row.get("prefix") or ""),
        "created_at": str(row.get("created_at") or ""),
        "revoked_at": str(row.get("revoked_at") or ""),
    }
