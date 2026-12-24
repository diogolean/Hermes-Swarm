"""Saved / reusable reference photos for HERDZ (Runpod Expert).

Library index: <home>/swarm-bot/saved-refs.json
Image copies:  <home>/media/refs/<id>.<ext>   (served through /api/refs/<id>/image)
Last-used reference per RunPod bot/conversation is kept in the same index.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
from difflib import SequenceMatcher
import time
import uuid
from pathlib import Path

INDEX_NAME = "saved-refs.json"
REFS_DIR = ("media", "refs")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
MAX_REF_BYTES = 40 * 1024 * 1024
MAX_LABEL = 32
MAX_REFS = 200
_LOCK = threading.RLock()


class SavedRefError(ValueError):
    pass


def index_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / INDEX_NAME


def refs_dir(home: Path) -> Path:
    return Path(home).joinpath(*REFS_DIR)


def _owner(home: Path) -> tuple[int, int] | None:
    try:
        from hermes_swarm.bot_host import profile_owner

        return profile_owner(Path(home))
    except Exception:
        return None


def _share(home: Path, path: Path, directory: bool = False) -> None:
    try:
        os.chmod(path, 0o755 if directory else 0o644)
        owner = _owner(home)
        if owner is not None and os.geteuid() == 0:
            os.chown(path, owner[0], owner[1])
    except OSError:
        return


BACKUP_KEEP = 40
_LOCK_STATE = threading.local()


def _backup_dir(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "saved-refs-backups"


def _trash_dir(home: Path) -> Path:
    return refs_dir(home) / ".trash"


class _IndexLock:
    """Thread lock + cross-process file lock around index read-modify-write."""

    def __enter__(self):
        _LOCK.acquire()
        depth = getattr(_LOCK_STATE, "depth", 0)
        self.handle = None
        if depth == 0:
            try:
                import fcntl

                parent = index_path(_LOCK_STATE.home).parent
                parent.mkdir(parents=True, exist_ok=True)
                self.handle = open(parent / "saved-refs.lock", "a+")
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                if self.handle is not None:
                    self.handle.close()
                self.handle = None
        _LOCK_STATE.depth = depth + 1
        return self

    def __exit__(self, *exc):
        _LOCK_STATE.depth = getattr(_LOCK_STATE, "depth", 1) - 1
        if _LOCK_STATE.depth == 0 and getattr(self, "handle", None) is not None:
            try:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            finally:
                self.handle.close()
        _LOCK.release()
        return False


class _locked:
    def __init__(self, home: Path):
        self.home = Path(home)

    def __enter__(self):
        if getattr(_LOCK_STATE, "depth", 0) == 0:
            _LOCK_STATE.home = self.home
        self.inner = _IndexLock()
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


def _parse_index(text: str) -> dict | None:
    try:
        data = json.loads(text or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    refs = [r for r in (data.get("refs") or []) if isinstance(r, dict) and r.get("id")]
    last = data.get("last") if isinstance(data.get("last"), dict) else {}
    deleted = data.get("deleted") if isinstance(data.get("deleted"), list) else []
    return {"refs": refs, "last": last, "deleted": deleted}


def _backups(home: Path) -> list[Path]:
    folder = _backup_dir(home)
    if not folder.is_dir():
        return []
    return sorted(folder.glob("saved-refs.*.json"), reverse=True)


def _load(home: Path) -> dict:
    path = index_path(home)
    if not path.is_file():
        # Index file vanished: recover the newest rolling backup instead of
        # silently starting empty (the next save would persist the loss).
        for backup in _backups(home):
            try:
                recovered = _parse_index(backup.read_text(encoding="utf-8"))
            except OSError:
                recovered = None
            if recovered is not None:
                return recovered
        return {"refs": [], "last": {}, "deleted": []}
    try:
        parsed = _parse_index(path.read_text(encoding="utf-8"))
    except OSError:
        parsed = None
    if parsed is not None:
        return parsed
    # Corrupt index: never silently treat it as empty (a later save would wipe
    # every saved reference). Recover the newest readable rolling backup.
    for backup in _backups(home):
        try:
            recovered = _parse_index(backup.read_text(encoding="utf-8"))
        except OSError:
            recovered = None
        if recovered is not None:
            return recovered
    raise SavedRefError("saved references index is unreadable; refusing to overwrite it")


def _live_home_guard(home: Path) -> None:
    """Tests must never write the live HERMES home."""
    if not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("HERMES_SWARM_TEST_GUARD") == "1"):
        return
    try:
        resolved = Path(home).resolve()
    except OSError:
        return
    for live in ("/srv/hermes", "/opt/data"):
        live_path = Path(live)
        if resolved == live_path or live_path in resolved.parents:
            raise SavedRefError(f"refusing to modify saved references in the live home {live} during a test")


def _rotate_backup(home: Path, path: Path) -> None:
    if not path.is_file():
        return
    folder = _backup_dir(home)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _share(home, folder, directory=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"{int((time.time() % 1) * 1_000_000):06d}Z"
        dest = folder / f"saved-refs.{stamp}-{uuid.uuid4().hex[:6]}.json"
        dest.write_bytes(path.read_bytes())
        _share(home, dest)
        for old in _backups(home)[BACKUP_KEEP:]:
            old.unlink(missing_ok=True)
    except OSError:
        return


def _save(home: Path, data: dict) -> None:
    _live_home_guard(home)
    path = index_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_backup(home, path)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=True, indent=1))
        fh.flush()
        os.fsync(fh.fileno())
    _share(home, tmp)
    os.replace(tmp, path)
    _share(home, path)
    _rotate_backup(home, path)  # newest backup mirrors the current index
    try:
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    except OSError:
        pass


def _to_trash(home: Path, target: Path, reason: str) -> Path | None:
    """Move a reference image to media/refs/.trash instead of deleting it."""
    if not target.is_file():
        return None
    trash = _trash_dir(home)
    trash.mkdir(parents=True, exist_ok=True)
    _share(home, trash, directory=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = trash / f"{stamp}-{uuid.uuid4().hex[:6]}-{target.name}"
    os.replace(target, dest)
    _share(home, dest)
    return dest


def _audit(home: Path, event: dict) -> None:
    try:
        path = Path(home) / "swarm-bot" / "saved-refs-audit.jsonl"
        event = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=True) + "\\n")
        _share(home, path)
    except OSError:
        return


def normalize_label(label: str) -> str:
    text = re.sub(r"\s+", " ", str(label or "")).strip()
    text = re.sub(r"[^\w \-.]", "", text, flags=re.UNICODE).strip(" .-_")
    return text[:MAX_LABEL].strip()


def label_key(label: str) -> str:
    return re.sub(r"[\s_\-]+", "", normalize_label(label).lower())


def sniff_suffix(data: bytes, name: str = "") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    suffix = Path(str(name or "")).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ""


def default_label(name: str) -> str:
    stem = Path(str(name or "")).stem
    stem = re.sub(r"^(?:image|img|screenshot|photo|pasted?|clipboard)[\s_\-]*", "", stem, flags=re.IGNORECASE)
    label = normalize_label(stem.replace("_", " "))
    if not label or re.fullmatch(r"[\d\s\-]*", label):
        label = "ref-" + time.strftime("%m%d-%H%M")
    return label


def _public(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "label": str(row.get("label") or ""),
        "name": str(row.get("name") or ""),
        "size": int(row.get("size") or 0),
        "created_at": float(row.get("created_at") or 0),
        "url": f"/api/refs/{row.get('id')}/image",
    }


def _revive_missing_files(home: Path) -> None:
    """If a saved reference image vanished from media/refs but a copy sits in
    the trash, or the index lost rows that backups still hold while their image
    is present, do nothing destructive; only restore image files from trash."""
    folder = refs_dir(home)
    trash = _trash_dir(home)
    if not trash.is_dir():
        return
    for row in _load(home)["refs"]:
        name = Path(str(row.get("file") or "")).name
        if not name or (folder / name).is_file():
            continue
        candidates = sorted(trash.glob(f"*-{name}"), reverse=True)
        if candidates:
            try:
                os.replace(candidates[0], folder / name)
                _share(home, folder / name)
                _audit(home, {"action": "revive-file", "id": str(row.get("id")), "from": candidates[0].name})
            except OSError:
                pass


def list_refs(home: Path) -> list[dict]:
    with _locked(home):
        _revive_missing_files(home)
        rows = _load(home)["refs"]
    rows = sorted(rows, key=lambda r: float(r.get("created_at") or 0), reverse=True)
    return [_public(r) for r in rows if ref_path(home, str(r.get("id"))) is not None]


def _row(home: Path, ref_id: str) -> dict | None:
    if not re.fullmatch(r"[a-f0-9]{8,32}", str(ref_id or "")):
        return None
    for row in _load(home)["refs"]:
        if str(row.get("id")) == ref_id:
            return row
    return None


def ref_path(home: Path, ref_id: str) -> Path | None:
    row = _row(home, ref_id)
    if row is None:
        return None
    root = refs_dir(home).resolve()
    target = (root / Path(str(row.get("file") or "")).name).resolve()
    if root not in target.parents or not target.is_file():
        return None
    return target


def find_by_label(home: Path, label: str) -> dict | None:
    key = label_key(label)
    if not key:
        return None
    rows = sorted(_load(home)["refs"], key=lambda r: float(r.get("created_at") or 0), reverse=True)
    for row in rows:
        if label_key(str(row.get("label") or "")) == key and ref_path(home, str(row["id"])) is not None:
            return _public(row)
    # prefix match when unambiguous (e.g. "soph" -> "sophie")
    hits = [r for r in rows if label_key(str(r.get("label") or "")).startswith(key) and ref_path(home, str(r["id"])) is not None]
    if len(hits) == 1 and len(key) >= 3:
        return _public(hits[0])
    return None


def save_ref(home: Path, data: bytes, name: str = "", label: str = "") -> dict:
    home = Path(home)
    _live_home_guard(home)
    if not data:
        raise SavedRefError("image is empty")
    if len(data) > MAX_REF_BYTES:
        raise SavedRefError("image is too large to save as a reference")
    suffix = sniff_suffix(data, name)
    if not suffix:
        raise SavedRefError("only PNG, JPG or WEBP images can be saved as references")
    clean = normalize_label(label) or default_label(name)
    digest = hashlib.sha256(data).hexdigest()
    with _locked(home):
        index = _load(home)
        folder = refs_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        _share(home, folder, directory=True)
        # Same label saved again: replace the image but keep the id stable.
        existing = next((r for r in index["refs"] if label_key(str(r.get("label") or "")) == label_key(clean)), None)
        if existing is not None:
            old = folder / Path(str(existing.get("file") or "")).name
            ref_id = str(existing["id"])
            target = folder / f"{ref_id}{suffix}"
            tmp = folder / f".{ref_id}.tmp"
            tmp.write_bytes(data)
            _share(home, tmp)
            os.replace(tmp, target)
            if old != target and old.is_file() and old.parent.resolve() == folder.resolve():
                _to_trash(home, old, "replaced")
            existing.update({"label": clean, "name": Path(str(name or "")).name, "file": target.name,
                             "size": len(data), "sha256": digest, "created_at": time.time()})
            _save(home, index)
            return _public(existing)
        if len(index["refs"]) >= MAX_REFS:
            raise SavedRefError(f"saved references limit reached ({MAX_REFS}); delete an old one first")
        ref_id = uuid.uuid4().hex[:16]
        target = folder / f"{ref_id}{suffix}"
        tmp = folder / f".{ref_id}.tmp"
        tmp.write_bytes(data)
        _share(home, tmp)
        os.replace(tmp, target)
        row = {"id": ref_id, "label": clean, "name": Path(str(name or "")).name, "file": target.name,
               "size": len(data), "sha256": digest, "created_at": time.time()}
        index["refs"].append(row)
        _save(home, index)
        return _public(row)


def delete_ref(home: Path, ref_id: str) -> bool:
    home = Path(home)
    _live_home_guard(home)
    with _locked(home):
        index = _load(home)
        row = next((r for r in index["refs"] if str(r.get("id")) == str(ref_id)), None)
        if row is None or not re.fullmatch(r"[a-f0-9]{8,32}", str(ref_id or "")):
            return False
        folder = refs_dir(home).resolve()
        target = (folder / Path(str(row.get("file") or "")).name).resolve()
        trashed = None
        if folder in target.parents and target.is_file():
            trashed = _to_trash(home, target, "deleted")
        index["refs"] = [r for r in index["refs"] if r is not row]
        if not isinstance(index.get("deleted"), list):
            index["deleted"] = []
        index["deleted"].append({**row, "deleted_at": time.time(),
                                 "trash_file": trashed.name if trashed else ""})
        index["deleted"] = index["deleted"][-200:]
        _audit(home, {"action": "delete", "id": str(ref_id), "label": str(row.get("label") or ""),
                      "trash_file": trashed.name if trashed else ""})
        for key, item in list(index["last"].items()):
            if isinstance(item, dict) and str(item.get("id") or "") == str(ref_id):
                index["last"].pop(key, None)
        _save(home, index)
        return True


def list_deleted_refs(home: Path) -> list[dict]:
    with _locked(Path(home)):
        rows = _load(Path(home)).get("deleted") or []
    return [dict(r) for r in rows if isinstance(r, dict)]


def restore_ref(home: Path, ref_id: str = "", label: str = "") -> dict | None:
    """Bring back the most recently deleted saved reference (by id or label)."""
    home = Path(home)
    _live_home_guard(home)
    with _locked(home):
        index = _load(home)
        deleted = [r for r in (index.get("deleted") or []) if isinstance(r, dict)]
        match = None
        for row in reversed(deleted):
            if ref_id and str(row.get("id")) == str(ref_id):
                match = row
                break
            if label and label_key(str(row.get("label") or "")) == label_key(label):
                match = row
                break
        if match is None:
            return None
        folder = refs_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        trash_name = Path(str(match.get("trash_file") or "")).name
        source = _trash_dir(home) / trash_name if trash_name else None
        target = folder / Path(str(match.get("file") or "")).name
        if source is None or not source.is_file():
            return None
        if not target.exists():
            os.replace(source, target)
            _share(home, target)
        row = {k: v for k, v in match.items() if k not in {"deleted_at", "trash_file"}}
        if not any(str(r.get("id")) == str(row.get("id")) for r in index["refs"]):
            index["refs"].append(row)
        index["deleted"] = [r for r in deleted if r is not match]
        _save(home, index)
        _audit(home, {"action": "restore", "id": str(row.get("id")), "label": str(row.get("label") or "")})
        return _public(row)


def _last_key(agent: str, conversation: str = "") -> str:
    agent = re.sub(r"[^\w\-]", "", str(agent or "runpod-expert")) or "runpod-expert"
    conv = re.sub(r"[^\w\-]", "", str(conversation or ""))
    return f"{agent}:{conv}" if conv else agent


def remember_last(home: Path, agent: str, path: str, conversation: str = "", label: str = "", ref_id: str = "") -> None:
    home = Path(home)
    src = Path(str(path or ""))
    if not src.is_file() or src.suffix.lower() not in IMAGE_SUFFIXES:
        return
    with _locked(home):
        index = _load(home)
        folder = refs_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        _share(home, folder, directory=True)
        stored = str(src)
        try:
            inside = folder.resolve() in src.resolve().parents
        except OSError:
            inside = False
        if not inside:
            # Copy so the reference survives staged-upload cleanup.
            key = _last_key(agent, conversation)
            safe = re.sub(r"[^\w\-]", "_", key)[:60]
            suffix = src.suffix.lower()
            target = folder / f"last-{safe}{suffix}"
            for old in folder.glob(f"last-{safe}.*"):
                if old != target:
                    old.unlink(missing_ok=True)
            tmp = folder / f".last-{safe}.tmp"
            tmp.write_bytes(src.read_bytes())
            _share(home, tmp)
            os.replace(tmp, target)
            stored = str(target)
        index["last"][_last_key(agent, conversation)] = {
            "path": stored, "label": str(label or ""), "id": str(ref_id or ""), "at": time.time(),
        }
        if conversation:
            index["last"][_last_key(agent)] = dict(index["last"][_last_key(agent, conversation)])
        _save(home, index)


def last_ref(home: Path, agent: str, conversation: str = "") -> dict | None:
    index = _load(home)
    for key in ([_last_key(agent, conversation)] if conversation else []) + [_last_key(agent)]:
        item = index["last"].get(key)
        if isinstance(item, dict) and item.get("path") and Path(str(item["path"])).is_file():
            return dict(item)
    return None


# ---------------------------------------------------------------- natural language

_REF_WORD = r"(?:refs?|refer[e\u00ea]ncias?|references?)"
_NAMED_PATTERNS = [
    # use ref greta / using the saved ref "greta" / com a ref sophie / usa a referência trump
    re.compile(
        r"\b(?:use|using|with|com|usa|usar|usando|utilize|utiliza|pega|pegue|pega\s+a)\s+(?:a\s+|o\s+|the\s+)?"
        r"(?:saved\s+|salva\s+|minha\s+|my\s+)?" + _REF_WORD + r"\s*(?:chamad[ao]\s+|named\s+|called\s+)?[:\-]?\s*"
        r"[\"'\u201c\u2018]?([\w][\w\-]{0,31})[\"'\u201d\u2019]?",
        re.IGNORECASE,
    ),
    # saved ref greta / ref salva greta
    re.compile(r"\b(?:saved\s+" + _REF_WORD + r"|" + _REF_WORD + r"\s+salva)\s*[:\-]?\s*[\"']?([\w][\w\-]{0,31})[\"']?", re.IGNORECASE),
    # ref: greta / ref=greta
    re.compile(r"\b" + _REF_WORD + r"\s*[:=]\s*[\"']?([\w][\w\-]{0,31})[\"']?", re.IGNORECASE),
]
_REF_WORD_TAILS = {"erencia", "erência", "erencias", "erências", "erence", "erences"}
_NOT_A_NAME = {
    "photo", "photos", "foto", "fotos", "image", "images", "imagem", "imagens", "picture", "pic", "pics",
    "reference", "referencia", "referência", "same", "mesma", "mesmo", "the", "a", "o", "de", "da", "do",
    "last", "previous", "anterior", "ultima", "última", "com", "with", "para", "for", "e", "and", "que",
    "qwen", "as", "essa", "esta", "this", "that", "uma", "um",
    "dela", "dele", "delas", "deles", "salva", "salvo", "salvas", "saved", "dela,", "minha", "meu",
    "my", "nela", "nele", "aqui", "ali", "embaixo", "acima", "enviada", "anexada", "attached",
}
_SAME_RE = re.compile(
    r"\b(?:mesm[ao]\s+(?:foto|imagem|refer[e\u00ea]ncia|ref|picture)|"
    r"same\s+(?:ref|reference|photo|image|picture|pic)|"
    r"(?:foto|imagem|refer[e\u00ea]ncia|ref)\s+(?:anterior|de\s+antes)|"
    r"(?:previous|last)\s+(?:ref|reference|photo))\b",
    re.IGNORECASE,
)


def named_ref_in_message(message: str) -> tuple[str, str]:
    """Return (name, matched_text) when the message names a saved reference."""
    raw = str(message or "")
    for pattern in _NAMED_PATTERNS:
        for m in pattern.finditer(raw):
            name = m.group(1).strip()
            if name.lower() in _NOT_A_NAME:
                continue
            if name.lower() in _REF_WORD_TAILS:
                # "refs?" matched the start of "referência": the captured tail is not a name.
                tail = re.match(r"\s*(?:d[aeo]s?\s+|of\s+)?[\"'\u201c\u2018]?([^\W\d][\w\-]{0,31})", raw[m.end():])
                if tail and tail.group(1).lower() not in _NOT_A_NAME:
                    return tail.group(1), m.group(0) + tail.group(0)
                continue
            return name, m.group(0)
    return "", ""


def asks_same_ref(message: str) -> bool:
    return bool(_SAME_RE.search(str(message or "")))


def strip_ref_phrases(message: str) -> str:
    text = str(message or "")
    for pattern in _NAMED_PATTERNS:
        text = pattern.sub(" ", text)
    text = _SAME_RE.sub(" ", text)
    text = re.sub(r"\b(?:usando|using|com|with)\s*(?=[:,.]|$)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+([:,.])", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,")
    return text



# ------------------------------------------------- fuzzy / dictated names
_REF_MENTION_RE = re.compile(
    r"\b(?:refs?|refer[e\u00ea]ncias?|references?|basead[ao]s?\s+(?:n[ao]s?|em)|based\s+on)\b",
    re.IGNORECASE,
)
_FUZZY_MIN_RATIO = 0.86
_FUZZY_MIN_LEN = 5


def mentions_reference(message: str) -> bool:
    return bool(_REF_MENTION_RE.search(str(message or "")))


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def fuzzy_ref_in_message(home: Path, message: str) -> dict | None:
    """Find a saved ref whose label appears in the message, tolerating spaces, punctuation,
    accents, case and small dictation typos ("referência da Tess Flawless" -> "Tesflawless").

    Only used when the message talks about a reference, and only when one saved ref is the clear best match.
    """
    raw = str(message or "")
    if not mentions_reference(raw):
        return None
    rows = [r for r in sorted(_load(home)["refs"], key=lambda r: float(r.get("created_at") or 0), reverse=True)
            if ref_path(home, str(r.get("id"))) is not None]
    if not rows:
        return None
    words = re.findall(r"\w+", raw, flags=re.UNICODE)
    grams: list[str] = []
    for n in (1, 2, 3, 4):
        for i in range(0, max(0, len(words) - n + 1)):
            g = _fold("".join(words[i:i + n]))
            if len(g) >= 3:
                grams.append(g)
    scored: list[tuple[float, dict]] = []
    for row in rows:
        key = _fold(row.get("label") or "")
        if len(key) < 3:
            continue
        best = 0.0
        for g in grams:
            if g == key:
                best = 1.0
                break
            if len(key) >= _FUZZY_MIN_LEN and len(g) >= _FUZZY_MIN_LEN:
                best = max(best, SequenceMatcher(None, g, key).ratio())
        scored.append((best, row))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    top, row = scored[0]
    if top < _FUZZY_MIN_RATIO:
        return None
    if len(scored) > 1 and scored[1][0] >= top - 0.03 and _fold(scored[1][1].get("label") or "") != _fold(row.get("label") or ""):
        return None  # ambiguous
    return _public(row)

_NAMED_REF_PHRASE_RE = re.compile(
    r"\b(?:refs?|refer[e\u00ea]ncias?|references?)\s+(?:(?:da|do|de|das|dos|of|chamad[ao]|named|called)\s+)?"
    r"[\"'\u201c\u2018]?(?!foto|imagem|photo|image|picture|anterior|mesma|same|last)([A-Za-z\u00c0-\u024f][\w\u00c0-\u024f\-]{2,})",
    re.IGNORECASE,
)


_NOT_REF_NAMES = _NOT_A_NAME | {
    "please", "favor", "no", "na", "em", "in", "on", "at", "aqui", "ali", "sexy", "dela", "dele", "dela,",
    "dela.", "salva", "salvas", "saved", "nova", "novo", "new", "outra", "outro", "other", "minha", "meu", "my",
    "nossa", "nosso", "acima", "abaixo", "abaixo,", "enviada", "anexada", "attached", "abaixo", "que", "pra",
    "para", "usando", "usando,", "dela?", "dela!", "none", "nenhuma", "qualquer", "essa", "esta", "desse", "dessa",
}


def _looks_like_named_reference(message: str) -> bool:
    """True when the message says 'referência da <Name>' / 'ref <Name>' etc. with a name-like word."""
    for m in _NAMED_REF_PHRASE_RE.finditer(str(message or "")):
        word = m.group(1).strip().lower().strip(",.!?")
        if word and word not in _NOT_REF_NAMES and not word.isdigit():
            return True
    return False


def resolve_chat_ref(
    home: Path,
    agent: str,
    message: str,
    *,
    conversation: str = "",
    saved_ref: str = "",
    has_attachments: bool = False,
) -> dict:
    """Resolve a saved / remembered reference for this chat turn.

    Returns {"path", "label", "id", "source", "explicit", "error"}.
    source: "selected" (composer pick), "named" ("use ref greta"), "same" ("mesma foto"), or "".
    """
    home = Path(home)
    out = {"path": "", "label": "", "id": "", "source": "", "explicit": False, "error": ""}
    saved_ref = str(saved_ref or "").strip()
    if saved_ref:
        row = _row(home, saved_ref)
        path = ref_path(home, saved_ref)
        if row is None or path is None:
            out["error"] = "The selected saved reference no longer exists. Pick another one or attach a photo."
            return out
        out.update({"path": str(path), "label": str(row.get("label") or ""), "id": saved_ref, "source": "selected", "explicit": True})
        return out
    if has_attachments:
        return out
    name, _matched = named_ref_in_message(message)
    if name:
        row = find_by_label(home, name)
        if row is None:
            row = fuzzy_ref_in_message(home, message)
        if row is None:
            labels = ", ".join(r["label"] for r in list_refs(home)) or "none saved yet"
            out.update({"source": "named", "error": f'Saved reference "{name}" was not found. Saved refs: {labels}.'})
            return out
        path = ref_path(home, row["id"])
        out.update({"path": str(path), "label": row["label"], "id": row["id"], "source": "named"})
        return out
    fuzzy = fuzzy_ref_in_message(home, message)
    if fuzzy is not None:
        path = ref_path(home, fuzzy["id"])
        out.update({"path": str(path), "label": fuzzy["label"], "id": fuzzy["id"], "source": "named"})
        return out
    if mentions_reference(message) and list_refs(home) and _looks_like_named_reference(message):
        labels = ", ".join(r["label"] for r in list_refs(home))
        out.update({"source": "named", "error": f"I could not match the reference named in your message to a saved ref. Saved refs: {labels}. Click it in Refs or write its exact name."})
        return out
    if asks_same_ref(message):
        item = last_ref(home, agent, conversation)
        if item is None:
            out.update({"source": "same", "error": "No previous reference photo is remembered yet. Attach a photo or use a saved ref (for example: use ref greta)."})
            return out
        out.update({"path": str(item["path"]), "label": str(item.get("label") or ""), "id": str(item.get("id") or ""), "source": "same"})
        return out
    return out


# ------------------------------------------------- user input images shown in the user's chat bubble
INPUTS_DIR = ("media", "inputs")
INPUTS_INDEX = "user-inputs.json"
MAX_INPUT_TURNS = 400


def _inputs_index(home: Path) -> Path:
    return Path(home) / "swarm-bot" / INPUTS_INDEX


def _load_inputs(home: Path) -> dict:
    path = _inputs_index(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def record_user_inputs(home: Path, agent: str, message_id: str, paths: list[str], labels: list[str] | None = None) -> list[str]:
    """Copy the user's input image(s) for this turn and remember them for the transcript."""
    home = Path(home)
    message_id = str(message_id or "")
    if not message_id:
        return []
    folder = home.joinpath(*INPUTS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    _share(home, folder, directory=True)
    stored: list[dict] = []
    for index, raw in enumerate(paths or []):
        src = Path(str(raw or ""))
        if not src.is_file() or src.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        suffix = ".jpg" if src.suffix.lower() == ".jpeg" else src.suffix.lower()
        target = folder / f"{re.sub(r'[^0-9A-Za-z_-]', '', message_id) or 'msg'}-{index}{suffix}"
        try:
            if src.resolve() != target.resolve():
                tmp = folder / f".{target.name}.tmp"
                tmp.write_bytes(src.read_bytes())
                _share(home, tmp)
                os.replace(tmp, target)
        except OSError:
            continue
        label = ""
        if labels and index < len(labels):
            label = str(labels[index] or "")
        stored.append({"name": f"inputs/{target.name}", "label": label or src.name})
    if not stored:
        return []
    with _locked(home):
        data = _load_inputs(home)
        data[message_id] = {"agent": str(agent or ""), "images": stored, "at": time.time()}
        if len(data) > MAX_INPUT_TURNS:
            ordered = sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("at") or 0))
            for key, row in ordered[: len(data) - MAX_INPUT_TURNS]:
                data.pop(key, None)
                for img in (row or {}).get("images") or []:
                    old = home / "media" / str(img.get("name") or "")
                    if old.is_file() and old.parent.resolve() == folder.resolve():
                        old.unlink(missing_ok=True)
        path = _inputs_index(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        tmp.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
        _share(home, tmp)
        os.replace(tmp, path)
    return [f"/api/media/file?name={item['name']}" for item in stored]


def attach_user_inputs(home: Path, messages: list) -> None:
    """Add input_images to user rows of a transcript page (in place)."""
    data = _load_inputs(Path(home))
    if not data:
        return
    for row in messages or []:
        if not isinstance(row, dict) or row.get("role") != "user":
            continue
        item = data.get(str(row.get("id") or ""))
        if not isinstance(item, dict):
            continue
        images = [
            {"url": f"/api/media/file?name={img.get('name')}", "label": str(img.get("label") or "")}
            for img in item.get("images") or []
            if isinstance(img, dict) and img.get("name") and (Path(home) / "media" / str(img.get("name"))).is_file()
        ]
        if images:
            row["input_images"] = images
