"""Saved reference photos for RunPod Expert Qwen-Image-Edit turns."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

_REF_ID = re.compile(r"^[a-f0-9]{8,32}$")
_SAME_REF = re.compile(
    r"\b(?:mesma\s+foto|same\s+(?:photo|ref|reference)|usar?\s+(?:a\s+)?ref|use\s+(?:the\s+)?ref)\b",
    re.IGNORECASE,
)
_NAMED_REF = re.compile(
    r"(?:refer[eê]ncia|reference|ref)\s+(?:da|do|de|of)\s+([A-Za-z][A-Za-z0-9 .'-]{1,40})",
    re.IGNORECASE,
)


def _root(home: Path) -> Path:
    path = Path(home) / "swarm-bot" / "saved-refs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _index_path(home: Path) -> Path:
    return _root(home) / "index.json"


def _load_index(home: Path) -> dict:
    path = _index_path(home)
    if not path.is_file():
        return {"refs": [], "last": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"refs": [], "last": {}}
    if not isinstance(data, dict):
        return {"refs": [], "last": {}}
    data.setdefault("refs", [])
    data.setdefault("last", {})
    return data


def _save_index(home: Path, data: dict) -> None:
    path = _index_path(home)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def save_ref(home: Path, payload: bytes, *, label: str = "") -> dict:
    ident = uuid.uuid4().hex[:12]
    folder = _root(home)
    target = folder / f"{ident}.png"
    target.write_bytes(payload)
    row = {"id": ident, "label": str(label or "").strip(), "path": str(target)}
    data = _load_index(home)
    refs = [item for item in data.get("refs") or [] if isinstance(item, dict) and item.get("id") != ident]
    refs.append(row)
    data["refs"] = refs
    _save_index(home, data)
    return row


def ref_path(home: Path, ident: str) -> Path:
    key = str(ident or "").strip()
    if not _REF_ID.fullmatch(key):
        raise FileNotFoundError("reference photo not found")
    path = _root(home) / f"{key}.png"
    if not path.is_file():
        raise FileNotFoundError("reference photo not found")
    return path


def _fold_label(label: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "", str(label or "").lower())
    return re.sub(r"(.)\1+", r"\1", raw)


def _find_ref(home: Path, ident: str = "", label: str = "") -> dict | None:
    data = _load_index(home)
    wanted_id = str(ident or "").strip()
    wanted_label = _fold_label(label)
    for row in data.get("refs") or []:
        if not isinstance(row, dict):
            continue
        if wanted_id and str(row.get("id") or "") == wanted_id:
            return row
        have = _fold_label(str(row.get("label") or ""))
        if wanted_label and have and (wanted_label in have or have in wanted_label):
            return row
    return None


def remember_last(home: Path, agent: str, path: str, *, conversation: str = "", label: str = "", ref_id: str = "") -> None:
    data = _load_index(home)
    last = data.get("last") if isinstance(data.get("last"), dict) else {}
    last[str(agent or "")] = {
        "path": str(path or ""),
        "conversation": str(conversation or ""),
        "label": str(label or ""),
        "id": str(ref_id or ""),
    }
    data["last"] = last
    _save_index(home, data)


def strip_ref_phrases(message: str) -> str:
    text = str(message or "")
    text = _NAMED_REF.sub(" ", text)
    text = _SAME_REF.sub(" ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def resolve_chat_ref(
    home: Path,
    agent: str,
    message: str,
    *,
    conversation: str = "",
    saved_ref: str = "",
    has_attachments: bool = False,
) -> dict:
    if saved_ref:
        row = _find_ref(home, ident=saved_ref)
        if row is None:
            return {"error": "Error: saved reference photo not found."}
        path = ref_path(home, str(row["id"]))
        return {"path": str(path), "id": row["id"], "label": row.get("label") or "", "source": "selected"}
    named = _NAMED_REF.search(message or "")
    if named:
        row = _find_ref(home, label=named.group(1))
        if row is not None:
            path = ref_path(home, str(row["id"]))
            return {"path": str(path), "id": row["id"], "label": row.get("label") or "", "source": "named"}
    if _SAME_REF.search(message or "") and not has_attachments:
        data = _load_index(home)
        last = (data.get("last") or {}).get(str(agent or "")) if isinstance(data.get("last"), dict) else None
        if isinstance(last, dict) and last.get("path") and Path(str(last["path"])).is_file():
            return {
                "path": str(last["path"]),
                "id": str(last.get("id") or ""),
                "label": str(last.get("label") or ""),
                "source": "last",
            }
    return {}
