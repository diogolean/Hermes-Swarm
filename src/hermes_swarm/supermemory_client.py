"""Supermemory search and add. The API key is never returned or logged."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from hermes_swarm.link_store import granted_api_named

DISCONNECTED = "Supermemory is not connected. Add a Supermemory API key in APIs & SSH."
DEFAULT_BASE = "https://api.supermemory.ai"


def _base() -> str:
    return (os.environ.get("SUPERMEMORY_BASE_URL") or DEFAULT_BASE).strip().rstrip("/") or DEFAULT_BASE


def _key(home: Path, agent: str) -> str:
    if agent == "captain-first-mate":
        return ""
    return granted_api_named(home, agent, "supermemory") or os.environ.get("SUPERMEMORY_API_KEY", "").strip()


def supermemory_status(home: Path, agent: str) -> dict:
    connected = bool(_key(home, agent))
    return {"connected": connected, "status": "Connected" if connected else "Not connected"}


def _post(path: str, key: str, payload: dict, *, opener=None) -> dict:
    request = Request(
        _base() + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    open_url = opener or urlopen
    try:
        with open_url(request, timeout=20) as response:
            raw = response.read().decode("utf-8") or "{}"
    except HTTPError:
        return {"error": "Supermemory request failed."}
    except (URLError, TimeoutError, OSError):
        return {"error": "Supermemory request failed."}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"error": "Supermemory returned no JSON."}
    return data if isinstance(data, dict) else {"results": data}


def supermemory_search(home: Path, agent: str, query: str, limit: int = 5, container_tag: str | None = None, *, opener=None) -> dict:
    key = _key(home, agent)
    if not key:
        return {"ok": False, "error": DISCONNECTED, "results": []}
    text = (query or "").strip()
    if not text:
        return {"ok": False, "error": "a query is required", "results": []}
    payload = {"q": text, "limit": max(1, min(int(limit or 5), 20))}
    if container_tag:
        payload["containerTag"] = container_tag
    data = _post("/v3/search", key, payload, opener=opener)
    if data.get("error"):
        return {"ok": False, "error": data["error"], "results": []}
    rows = data.get("results") if isinstance(data.get("results"), list) else data.get("documents") or []
    clean = []
    for row in rows:
        if isinstance(row, dict):
            clean.append({"id": str(row.get("id") or ""), "content": str(row.get("content") or row.get("text") or "")[:500]})
    return {"ok": True, "results": clean}


def supermemory_add(home: Path, agent: str, content: str, metadata: dict | None = None, container_tag: str | None = None, *, opener=None) -> dict:
    key = _key(home, agent)
    if not key:
        return {"ok": False, "error": DISCONNECTED}
    text = (content or "").strip()
    if not text:
        return {"ok": False, "error": "content is required"}
    payload = {"content": text}
    if isinstance(metadata, dict):
        payload["metadata"] = metadata
    if container_tag:
        payload["containerTag"] = container_tag
    data = _post("/v3/documents", key, payload, opener=opener)
    if data.get("error"):
        return {"ok": False, "error": data["error"]}
    return {"ok": True, "id": str(data.get("id") or "")}
