"""Panel transcripts live in the Hermes profile state.db.

The browser does not keep a copy. A Telegram topic and the panel agent that
owns that topic read and write the same session row.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import uuid
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from hermes_swarm.bot_agents import Agent

# The captain profile is a separate bot. HERDZ never reads or writes it.
SKIP_PROFILES = frozenset({"captain-first-mate"})
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
_PEER_LINE = 500


def api_profile(agent_id: str) -> str:
    return "default" if agent_id in {"", "general", "default"} else agent_id


def state_db(home: Path, agent_id: str) -> Path:
    if api_profile(agent_id) == "default":
        return home / "state.db"
    return home / "profiles" / agent_id / "state.db"


def telegram_session_key(agent_id: str, chat_id: str, thread_id: str) -> str:
    """Same layout Hermes uses for a shared forum topic."""
    namespace = "agent:main" if api_profile(agent_id) == "default" else f"agent:{agent_id}"
    return f"{namespace}:telegram:group:{chat_id}:{thread_id}"


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"pragma table_info({table})")}


def _owner_of(path: Path) -> tuple[int, int] | None:
    target = path if path.exists() else path.parent
    if not target.exists():
        return None
    try:
        stat = target.stat()
    except OSError:
        return None
    return stat.st_uid, stat.st_gid


def _restore_owner(db: Path, owner: tuple[int, int] | None) -> None:
    """Put state.db and its WAL/SHM back to the Hermes uid after a root write.

    The panel process runs as root. SQLite creates ``-wal`` and ``-shm`` as
    the effective uid, and Hermes (uid 10000 on the VPS) then cannot open them.
    """
    if owner is None:
        return
    try:
        if os.geteuid() != 0:
            return
    except AttributeError:
        return
    uid, gid = owner
    for suffix in ("", "-wal", "-shm"):
        path = db if suffix == "" else Path(f"{db}{suffix}")
        if not path.exists():
            continue
        try:
            current = path.stat()
            if current.st_uid != uid or current.st_gid != gid:
                os.chown(path, uid, gid)
        except OSError:
            continue


@contextmanager
def _read_conn(db: Path) -> Iterator[sqlite3.Connection]:
    owner = _owner_of(db)
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        yield connection
    finally:
        connection.close()
        _restore_owner(db, owner)


@contextmanager
def _write_conn(db: Path) -> Iterator[sqlite3.Connection]:
    owner = _owner_of(db)
    connection = sqlite3.connect(db, timeout=30)
    try:
        yield connection
    finally:
        connection.close()
        _restore_owner(db, owner)


def find_thread_session(db: Path, thread_id: str) -> str:
    if not thread_id.isdigit() or not db.is_file():
        return ""
    try:
        with _read_conn(db) as connection:
            row = connection.execute(
                "select id from sessions where source = 'telegram' and thread_id = ? order by last_activity_at desc limit 1",
                (thread_id,),
            ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


# --- Panel conversations ("+ New chat") -------------------------------------
# A request thread sets this to (agent_id, session_id) while it handles a chat
# turn sent inside a user-created panel conversation. Every helper that resolves
# the agent's transcript session or gateway API session then targets that
# conversation, so the Main conversation is never touched and the gateway starts
# the conversation with an empty history.
_PANEL_CONV: "contextvars.ContextVar[tuple[str, str] | None]" = contextvars.ContextVar("herdz_panel_conversation", default=None)
PANEL_CHAT_PREFIX = "swarm-chat-"
_PANEL_CHAT_RE = re.compile(r"^swarm-chat-([a-z0-9][a-z0-9-]{0,63})-([a-f0-9]{6,16})$")


def set_panel_conversation(agent_id: str, session_id: str):
    return _PANEL_CONV.set((agent_id, session_id) if agent_id and session_id else None)


def reset_panel_conversation(token) -> None:
    try:
        _PANEL_CONV.reset(token)
    except (ValueError, LookupError):
        _PANEL_CONV.set(None)


def active_panel_conversation(agent_id: str) -> str:
    current = _PANEL_CONV.get()
    if current and current[0] == agent_id:
        return current[1]
    return ""


def is_panel_chat_session(session_id: str, agent_id: str = "") -> bool:
    match = _PANEL_CHAT_RE.fullmatch(str(session_id or ""))
    if not match:
        return False
    return not agent_id or match.group(1) == agent_id


def panel_api_session(agent_id: str) -> str:
    """Session id for gateway runs. It is not a Telegram topic session.

    Admission rejects ``source=telegram`` rows with 409. The panel still
    shows that topic transcript and sends it as conversation history.
    """
    override = active_panel_conversation(agent_id)
    if override:
        return f"swarm-panel-{override}"[:160]
    raw = (agent_id or "general").strip() or "general"
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", raw).strip("-") or "general"
    return f"swarm-panel-{safe}"[:160]


def resolve_chat_target(home: Path | None, agent: Agent) -> tuple[str, str]:
    """Profile API name and the session whose transcript the panel shows.

    A Telegram topic that already has a row wins for display. Runs use
    ``panel_api_session`` instead, because that row is not API-owned.
    """
    profile = api_profile(agent.id)
    override = active_panel_conversation(agent.id)
    if override:
        return profile, override
    if home is None:
        return profile, f"swarm-panel-{agent.id}"
    if agent.topic_id:
        places = [(profile, state_db(home, agent.id))]
        if profile != "default":
            places.append(("default", home / "state.db"))
        for candidate, db in places:
            found = find_thread_session(db, agent.topic_id)
            if found:
                return candidate, found
    return profile, f"swarm-{agent.id}"


def latest_preview(home: Path | None, agent: Agent, limit: int = 140) -> str:
    """First words of the newest panel or Telegram message for this agent."""
    if home is None:
        return ""
    _profile, session_id = resolve_chat_target(home, agent)
    lines = read_transcript(db_for_profile(home, _profile), session_id, limit=1)
    if not lines:
        return ""
    from hermes_swarm.dsml import preview_text

    text = preview_text(lines[-1]["text"])
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _run_links_path(home: Path, agent_id: str) -> Path:
    return home / "swarm-bot" / "run-links" / f"{agent_id}.json"


def _load_panel_sidecar(path: Path) -> tuple[dict[str, str], dict[str, dict]]:
    if not path.is_file():
        return {}, {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}
    if not isinstance(payload, dict):
        return {}, {}
    if "runs" in payload or "exports" in payload:
        runs = payload.get("runs") if isinstance(payload.get("runs"), dict) else {}
        exports = payload.get("exports") if isinstance(payload.get("exports"), dict) else {}
        return (
            {str(k): str(v) for k, v in runs.items() if k and v},
            {str(k): dict(v) for k, v in exports.items() if k and isinstance(v, dict)},
        )
    return {str(key): str(value) for key, value in payload.items() if key and value}, {}


def _save_panel_sidecar(path: Path, runs: dict[str, str], exports: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(runs) > 400:
        for key in sorted(runs, key=lambda item: int(item) if item.isdigit() else 0)[: len(runs) - 400]:
            runs.pop(key, None)
    if len(exports) > 200:
        for key in sorted(exports, key=lambda item: int(item) if item.isdigit() else 0)[: len(exports) - 200]:
            exports.pop(key, None)
    path.write_text(json.dumps({"runs": runs, "exports": exports}, indent=0), encoding="utf-8")


def load_panel_run_links(home: Path | None, agent_id: str) -> dict[str, str]:
    if home is None or not agent_id:
        return {}
    runs, _exports = _load_panel_sidecar(_run_links_path(home, agent_id))
    return runs


def load_panel_export_links(home: Path | None, agent_id: str) -> dict[str, dict]:
    if home is None or not agent_id:
        return {}
    _runs, exports = _load_panel_sidecar(_run_links_path(home, agent_id))
    return exports


def save_panel_run_link(home: Path | None, agent_id: str, message_id: str, run_id: str) -> None:
    if home is None or not agent_id or not message_id or not run_id:
        return
    path = _run_links_path(home, agent_id)
    runs, exports = _load_panel_sidecar(path)
    runs[str(message_id)] = str(run_id)
    _save_panel_sidecar(path, runs, exports)


def message_id_for_run(home: Path | None, agent_id: str, run_id: str) -> str:
    if not run_id:
        return ""
    for message_id, linked in load_panel_run_links(home, agent_id).items():
        if linked == run_id:
            return str(message_id)
    return ""


def update_assistant_turn(db: Path, session_id: str, assistant_message_id: str, assistant_text: str) -> bool:
    if not db.is_file() or not session_id or not assistant_message_id:
        return False
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "content" not in columns:
                return False
            cur = connection.execute(
                "update messages set content = ? where id = ? and session_id = ? and role = 'assistant'",
                (assistant_text.strip(), int(assistant_message_id), session_id),
            )
            connection.commit()
            return cur.rowcount > 0
    except sqlite3.Error:
        return False


def pop_panel_message_sidecar(home: Path | None, agent_id: str, message_id: str) -> tuple[str, dict[str, str] | None]:
    if home is None or not agent_id or not message_id:
        return "", None
    path = _run_links_path(home, agent_id)
    runs, exports = _load_panel_sidecar(path)
    run_id = str(runs.pop(str(message_id), "") or "")
    export_raw = exports.pop(str(message_id), None)
    export = dict(export_raw) if isinstance(export_raw, dict) else None
    _save_panel_sidecar(path, runs, exports)
    return run_id, export


def _unlink_attachment_file(home: Path, relative_path: str) -> bool:
    rel = (relative_path or "").strip().lstrip("/")
    if not rel or ".." in rel.split("/"):
        return False
    target = (home / "attachments" / rel).resolve()
    root = (home / "attachments").resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        return False
    try:
        target.unlink()
    except OSError:
        return False
    return True


def deactivate_message(db: Path, session_id: str, message_id: str) -> bool:
    if not db.is_file() or not session_id or not str(message_id).isdigit():
        return False
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "session_id" not in columns or "role" not in columns:
                return False
            mid = int(message_id)
            if "active" in columns:
                cur = connection.execute(
                    "update messages set active = 0 where id = ? and session_id = ? and role in ('user', 'assistant') and ifnull(active, 1) = 1",
                    (mid, session_id),
                )
            else:
                cur = connection.execute(
                    "delete from messages where id = ? and session_id = ? and role in ('user', 'assistant')",
                    (mid, session_id),
                )
            connection.commit()
            return cur.rowcount > 0
    except sqlite3.Error:
        return False


def deactivate_session_messages(db: Path, session_id: str) -> int:
    if not db.is_file() or not session_id:
        return 0
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "session_id" not in columns:
                return 0
            if "active" in columns:
                cur = connection.execute(
                    "update messages set active = 0 where session_id = ? and role in ('user', 'assistant') and ifnull(active, 1) = 1",
                    (session_id,),
                )
            else:
                cur = connection.execute(
                    "delete from messages where session_id = ? and role in ('user', 'assistant')",
                    (session_id,),
                )
            connection.commit()
            return int(cur.rowcount or 0)
    except sqlite3.Error:
        return 0


def clear_panel_session_context(
    home: Path | None,
    agent: Agent,
    *,
    profile: str = "",
    session_id: str = "",
) -> dict[str, object]:
    if home is None:
        raise ValueError("hermes home is not configured")
    if agent.id in SKIP_PROFILES or profile in SKIP_PROFILES:
        raise ValueError("agent is not available")
    if profile and session_id:
        api_profile, session_id = parse_composite(f"{profile}:{session_id}")
    else:
        api_profile, session_id = resolve_chat_target(home, agent)
    db = db_for_profile(home, api_profile)
    path = _run_links_path(home, agent.id)
    _runs, exports = _load_panel_sidecar(path)
    removed_files = 0
    for export in exports.values():
        if isinstance(export, dict) and export.get("path"):
            if _unlink_attachment_file(home, str(export["path"])):
                removed_files += 1
    _save_panel_sidecar(path, {}, {})
    cleared = deactivate_session_messages(db, session_id)
    return {
        "ok": True,
        "session": session_id,
        "messages_cleared": cleared,
        "removed_export_files": removed_files,
    }


_MEDIA_REF_RE = re.compile(
    r"\[\[(herdz-image|herdz-video|civitai-image|herdz-zip):([^\]]+)\]\]"
    r"|!?\[[^\]\n]*\]\((herdz-image|herdz-video):([^)\s]+)\)"
)


def _ref_parts(m: "re.Match[str]") -> tuple[str, str]:
    if m.group(1) is not None:
        return m.group(1), m.group(2).strip()
    return m.group(3), m.group(4).strip()


def _refs_from_text(text: str) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    zips: set[str] = set()
    for m in _MEDIA_REF_RE.finditer(text or ""):
        kind, arg = _ref_parts(m)
        if kind == "herdz-zip":
            m = re.search(r"batch=([A-Za-z0-9_-]+)", arg)
            if m:
                zips.add(m.group(1))
        else:
            paths.add(arg.strip())
    return paths, zips


def _message_media_refs(db: Path, session_id: str, message_id: str) -> tuple[set[str], set[str]]:
    if not db.is_file() or not str(message_id).isdigit():
        return set(), set()
    try:
        with _read_conn(db) as connection:
            row = connection.execute(
                "select content from messages where id = ? and session_id = ?", (int(message_id), session_id)
            ).fetchone()
    except sqlite3.Error:
        return set(), set()
    return _refs_from_text(str(row[0] or "")) if row else (set(), set())


def _strip_media_refs_everywhere(db: Path, session_id: str, refs: tuple[set[str], set[str]]) -> None:
    """After a media card is deleted, drop every other stored copy of the same media so it never reappears."""
    paths, zips = refs
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            active = "and ifnull(active, 1) = 1" if "active" in columns else ""
            rows = connection.execute(
                f"select id, content from messages where session_id = ? and role = 'assistant' and (content like '%[[%' or content like '%](herdz-%') {active}",
                (session_id,),
            ).fetchall()
            for mid, content in rows:
                text = str(content or "")

                def repl(m: "re.Match[str]") -> str:
                    kind, arg = _ref_parts(m)
                    if kind == "herdz-zip":
                        b = re.search(r"batch=([A-Za-z0-9_-]+)", arg)
                        if b and b.group(1) in zips:
                            return ""
                        if not b and paths:
                            return ""
                        return m.group(0)
                    if arg in paths:
                        return ""
                    return m.group(0)

                new = _MEDIA_REF_RE.sub(repl, text)
                if new == text:
                    continue
                new = re.sub(r"[ \t]+\n", "\n", new)
                new = re.sub(r"\n{3,}", "\n\n", new).strip()
                leftover = re.sub(r"(?:^|\n)(?:Model:|RunPod batch done|RunPod PuLID batch)[^\n]*", "", new).strip()
                if "active" in columns and not leftover:
                    connection.execute("update messages set content = ?, active = 0 where id = ?", (new, mid))
                else:
                    connection.execute("update messages set content = ? where id = ?", (new, mid))
            connection.commit()
    except sqlite3.Error:
        return


def dedupe_media_rows(lines: list[dict]) -> list[dict]:
    """Show each generated image/video once per turn (live card + final reply can both carry it)."""
    out: list[dict] = []
    seen: set[str] = set()
    turn_images: list[int] = []
    turn_start = 0

    def close_turn() -> None:
        imgs = set()
        for idx in range(turn_start, len(out)):
            for m in _MEDIA_REF_RE.finditer(str(out[idx].get("text") or "")):
                kind, arg = _ref_parts(m)
                if kind in {"herdz-image", "civitai-image"}:
                    imgs.add(arg)
        if len(imgs) <= 1:
            for idx in range(turn_start, len(out)):
                txt = str(out[idx].get("text") or "")
                if "batch done" in txt or "batch stopped" in txt or "[[herdz-zip:" in txt or "[[herdz-batch:" in txt:
                    cleaned = re.sub(r"\[\[herdz-(?:zip|batch):[^\]]*\]\]", "", txt)
                    cleaned = re.sub(r"(?:^|\n)RunPod (?:PuLID )?batch (?:done|stopped)[^\n]*", "", cleaned).strip()
                    out[idx] = {**out[idx], "text": cleaned}

    for row in lines:
        if row.get("role") == "user":
            close_turn()
            out.append(row)
            seen = set()
            turn_start = len(out)
            continue
        text = str(row.get("text") or "")
        if row.get("role") != "assistant" or ("[[" not in text and "](herdz-" not in text):
            out.append(row)
            continue

        def repl(m: "re.Match[str]") -> str:
            kind, arg = _ref_parts(m)
            if kind == "herdz-zip":
                return m.group(0)
            if arg in seen:
                return ""
            seen.add(arg)
            return m.group(0)

        new = _MEDIA_REF_RE.sub(repl, text)
        if new != text:
            new = re.sub(r"[ \t]+\n", "\n", new)
            new = re.sub(r"\n{3,}", "\n\n", new).strip()
            body = re.sub(r"(?:^|\n)Model:\s*[^\n]+", "", new).strip()
            if not body:
                continue
            row = {**row, "text": new}
        out.append(row)
    close_turn()
    return [r for r in out if str(r.get("text") or "").strip()]


def delete_panel_message(
    home: Path | None,
    agent: Agent,
    message_id: str,
    *,
    profile: str = "",
    session_id: str = "",
) -> dict[str, object]:
    """Remove one stored message from model context. Drops output files linked to that turn."""
    if home is None:
        raise ValueError("hermes home is not configured")
    if agent.id in SKIP_PROFILES or profile in SKIP_PROFILES:
        raise ValueError("agent is not available")
    if profile and session_id:
        api_profile, session_id = parse_composite(f"{profile}:{session_id}")
    else:
        api_profile, session_id = resolve_chat_target(home, agent)
    db = db_for_profile(home, api_profile)
    media_refs = _message_media_refs(db, session_id, message_id)
    if not deactivate_message(db, session_id, message_id):
        raise ValueError("message not found")
    if media_refs[0] or media_refs[1]:
        _strip_media_refs_everywhere(db, session_id, media_refs)
    _run_id, export = pop_panel_message_sidecar(home, agent.id, str(message_id))
    removed_file = False
    if export and export.get("path"):
        removed_file = _unlink_attachment_file(home, str(export["path"]))
    return {
        "ok": True,
        "session": session_id,
        "message_id": str(message_id),
        "removed_export_file": removed_file,
    }


def save_panel_export_link(home: Path | None, agent_id: str, message_id: str, export: dict[str, str]) -> None:
    if home is None or not agent_id or not message_id or not export:
        return
    path = _run_links_path(home, agent_id)
    runs, exports = _load_panel_sidecar(path)
    exports[str(message_id)] = {k: str(export.get(k) or "") for k in ("name", "path", "url", "kind") if export.get(k)}
    _save_panel_sidecar(path, runs, exports)


def read_transcript_page(
    db: Path,
    session_id: str,
    *,
    limit: int = 40,
    before_id: int | None = None,
    run_links: dict[str, str] | None = None,
    export_links: dict[str, dict] | None = None,
) -> dict[str, object]:
    """Return the newest window of chat rows, oldest first. `before_id` loads older rows."""
    if not session_id or not db.is_file():
        return {"messages": [], "has_more": False}
    capped = max(1, min(int(limit), 120))
    try:
        with _read_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "content" not in columns or "role" not in columns:
                return {"messages": [], "has_more": False}
            active = "and ifnull(active, 1) = 1" if "active" in columns else ""
            params: list[object] = [session_id]
            older = ""
            if before_id is not None and before_id > 0:
                older = "and id < ?"
                params.append(int(before_id))
            params.append(capped)
            rows = connection.execute(
                f"select id, role, content from messages where session_id = ? and role in ('user', 'assistant') {active} {older} order by id desc limit ?",
                tuple(params),
            ).fetchall()
    except sqlite3.Error:
        return {"messages": [], "has_more": False}
    links = run_links or {}
    exports = export_links or {}
    lines: list[dict[str, str]] = []
    for message_id, role, content in reversed(rows):
        text = str(content or "").strip()
        if role in {"user", "assistant"} and text:
            row: dict[str, str] = {"id": str(message_id), "role": role, "text": text}
            if role == "assistant":
                run_id = links.get(str(message_id), "")
                if run_id:
                    row["run_id"] = run_id
                export = exports.get(str(message_id))
                if isinstance(export, dict) and export.get("url"):
                    row["export"] = export
            lines.append(row)
    return {"messages": dedupe_media_rows(reorder_generation_notes(lines)), "has_more": len(rows) >= capped}


def read_transcript(db: Path, session_id: str, limit: int = 80) -> list[dict[str, str]]:
    page = read_transcript_page(db, session_id, limit=limit)
    messages = page.get("messages") if isinstance(page.get("messages"), list) else []
    return [{"role": str(item.get("role") or ""), "text": str(item.get("text") or "")} for item in messages if isinstance(item, dict)]


def bind_thread(db: Path, session_id: str, agent_id: str, chat_id: str, thread_id: str) -> None:
    """Attach a Hermes session row to the forum topic, when that row is ours to claim."""
    if not db.is_file() or not session_id or not thread_id.isdigit() or not chat_id:
        return
    if str(session_id).startswith(PANEL_CHAT_PREFIX):
        return  # user-created panel conversations are never bound to a Telegram topic
    existing = find_thread_session(db, thread_id)
    if existing and existing != session_id:
        return
    key = telegram_session_key(agent_id, chat_id, thread_id)
    profile_name = "default" if api_profile(agent_id) == "default" else agent_id
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "sessions")
            fields = {
                "source": "telegram",
                "created_source": "telegram",
                "thread_id": thread_id,
                "chat_id": chat_id,
                "chat_type": "group",
                "session_key": key,
                "profile_name": profile_name,
            }
            present = {name: value for name, value in fields.items() if name in columns}
            found = connection.execute("select id from sessions where id = ?", (session_id,)).fetchone()
            if found:
                assignments = ", ".join(f"{name} = ?" for name in present)
                connection.execute(
                    f"update sessions set {assignments} where id = ?",
                    (*present.values(), session_id),
                )
            elif "id" in columns:
                names = ["id", *present.keys()]
                placeholders = ", ".join("?" for _ in names)
                connection.execute(
                    f"insert into sessions ({', '.join(names)}) values ({placeholders})",
                    (session_id, *present.values()),
                )
            connection.commit()
    except sqlite3.Error:
        return


def append_assistant_note(db: Path, session_id: str, text: str, *, key: str = "") -> str:
    """Store one assistant message. A repeated key does not insert again."""
    body = (text or "").strip()
    if not body or not session_id or "captain-first-mate" in db.parts:
        return ""
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _write_conn(db) as connection:
            existing = connection.execute(
                "select name from sqlite_master where type = 'table' and name = 'messages'"
            ).fetchone()
            if not existing:
                connection.execute(
                    "create table messages ("
                    "id integer primary key autoincrement, session_id text, role text, "
                    "content text, timestamp real, active integer, platform_message_id text)"
                )
            columns = _columns(connection, "messages")
            if key and "platform_message_id" in columns:
                found = connection.execute(
                    "select id from messages where session_id = ? and role = 'assistant' and platform_message_id = ? limit 1",
                    (session_id, key),
                ).fetchone()
                if found:
                    return str(found[0])
            if "content" in columns:
                found = connection.execute(
                    "select id from messages where session_id = ? and role = 'assistant' and content = ? limit 1",
                    (session_id, body),
                ).fetchone()
                if found:
                    return str(found[0])
            payload = {
                "session_id": session_id,
                "role": "assistant",
                "content": body,
                "timestamp": time.time(),
                "active": 1,
            }
            if key and "platform_message_id" in columns:
                payload["platform_message_id"] = key
            names = [name for name in payload if name in columns]
            connection.execute(
                f"insert into messages ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
                tuple(payload[name] for name in names),
            )
            message_id = str(connection.execute("select last_insert_rowid()").fetchone()[0])
            connection.commit()
    except sqlite3.Error:
        return ""
    return message_id



_GEN_NOTE_PREFIXES = ("Input prompt (", "RunPod batch done", "RunPod batch stopped", "RunPod PuLID batch")


def is_generation_note(role: str, text: str) -> bool:
    """Assistant rows written live by media generation (prompt notes, images, videos, zips)."""
    if role != "assistant":
        return False
    body = (text or "").strip()
    if body.startswith(_GEN_NOTE_PREFIXES):
        return True
    return "[[herdz-image:" in body or "[[herdz-video:" in body or "[[herdz-zip:" in body


def reorder_generation_notes(lines: list[dict]) -> list[dict]:
    """Older turns stored live generation notes BEFORE the user message that requested them.

    Move each run of generation notes that is immediately followed by a user message to just after that
    user message, so the user's bubble always comes before the prompt/image/video cards of that turn.
    """
    out: list[dict] = []
    i = 0
    n = len(lines)
    while i < n:
        row = lines[i]
        if is_generation_note(str(row.get("role") or ""), str(row.get("text") or "")):
            j = i
            while j < n and is_generation_note(str(lines[j].get("role") or ""), str(lines[j].get("text") or "")):
                j += 1
            if j < n and str(lines[j].get("role") or "") == "user":
                out.append(lines[j])
                out.extend(lines[i:j])
                i = j + 1
                continue
            out.extend(lines[i:j])
            i = j
            continue
        out.append(row)
        i += 1
    return out


def append_user_message(db: Path, session_id: str, text: str, *, key: str) -> str:
    """Store the user's message at the start of a turn so later live notes are stored after it."""
    body = (text or "").strip()
    if not body or not session_id or not key or not db.is_file() or "captain-first-mate" in db.parts:
        return ""
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "content" not in columns or "role" not in columns or "platform_message_id" not in columns:
                return ""
            found = connection.execute(
                "select id from messages where session_id = ? and role = 'user' and platform_message_id = ? limit 1",
                (session_id, key),
            ).fetchone()
            if found:
                return str(found[0])
            payload = {"session_id": session_id, "role": "user", "content": body, "timestamp": time.time(), "active": 1, "platform_message_id": key}
            names = [name for name in payload if name in columns]
            connection.execute(
                f"insert into messages ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
                tuple(payload[name] for name in names),
            )
            message_id = str(connection.execute("select last_insert_rowid()").fetchone()[0])
            connection.commit()
            return message_id
    except sqlite3.Error:
        return ""

def append_turn(
    db: Path,
    session_id: str,
    user_text: str,
    assistant_text: str,
    *,
    home: Path | None = None,
    agent_id: str = "",
    run_id: str = "",
    platform_message_id: str = "",
    session_source: str = "panel",
    profile_name: str = "",
) -> str:
    """Write a turn when the gateway has not already stored the same one.

    ``platform_message_id`` (for example ``ask:<uuid>`` or ``backfill:<session>:<id>``)
    makes a retry return the existing assistant row instead of inserting again.
    The sessions row is updated in the same transaction. Message text is not logged.
    """
    if not db.is_file() or not session_id:
        return ""
    user_text = user_text.strip()
    assistant_text = assistant_text.strip()
    key = platform_message_id.strip()
    if key:
        existing = find_idempotent_turn(home, db, session_id, key)
        if existing:
            assistant_id = existing["message_id"]
            if assistant_text:
                update_assistant_turn(db, session_id, assistant_id, assistant_text)
            return assistant_id
    if run_id and home is not None and agent_id:
        existing_run = message_id_for_run(home, agent_id, run_id)
        if existing_run and update_assistant_turn(db, session_id, existing_run, assistant_text):
            if key and home is not None:
                _remember_key(home, key, session_id, existing_run)
            return existing_run
    early_user_id = ""
    if run_id:
        try:
            with _read_conn(db) as connection:
                cols = _columns(connection, "messages")
                if "platform_message_id" in cols:
                    found = connection.execute(
                        "select id from messages where session_id = ? and role = 'user' and platform_message_id = ? order by id desc limit 1",
                        (session_id, f"panel-user:{run_id}"),
                    ).fetchone()
                    early_user_id = str(found[0]) if found else ""
        except sqlite3.Error:
            early_user_id = ""
    current = read_transcript(db, session_id)
    same_turn = (
        len(current) >= 2
        and current[-2]["role"] == "user"
        and current[-2]["text"] == user_text
        and current[-1]["role"] == "assistant"
        and current[-1]["text"] == assistant_text
    )
    if same_turn:
        try:
            with _read_conn(db) as connection:
                row = connection.execute(
                    "select id from messages where session_id = ? and role = 'assistant' order by id desc limit 1",
                    (session_id,),
                ).fetchone()
        except sqlite3.Error:
            return ""
        assistant_id = str(row[0]) if row else ""
        if assistant_id and key and home is not None:
            _remember_key(home, key, session_id, assistant_id)
        return assistant_id
    now = time.time()
    try:
        with _write_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "session_id" not in columns or "role" not in columns or "content" not in columns:
                return ""
            assistant_id = ""

            def insert(role: str, text: str, stamp: float) -> None:
                nonlocal assistant_id
                payload = {
                    "session_id": session_id,
                    "role": role,
                    "content": text,
                    "timestamp": stamp,
                    "active": 1,
                }
                if key and role == "user" and "platform_message_id" in columns:
                    payload["platform_message_id"] = key
                names = [name for name in payload if name in columns]
                connection.execute(
                    f"insert into messages ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
                    tuple(payload[name] for name in names),
                )
                if role == "assistant":
                    assistant_id = str(connection.execute("select last_insert_rowid()").fetchone()[0])

            if not early_user_id:
                insert("user", user_text, now)
            insert("assistant", assistant_text, now + 0.001)
            try:
                connection.execute("savepoint session_row")
                _upsert_session(
                    connection,
                    session_id,
                    source=session_source or "panel",
                    profile_name=profile_name,
                    stamp=now + 0.001,
                )
                connection.execute("release session_row")
            except sqlite3.Error:
                connection.execute("rollback to session_row")
                connection.execute("release session_row")
            connection.commit()
    except sqlite3.Error:
        return ""
    if assistant_id and key and home is not None:
        _remember_key(home, key, session_id, assistant_id)
    return assistant_id


def command_rows(home: Path) -> list[tuple[str, str, str]]:
    """User commands already stored by the gateway: key, text, thread id."""
    found: list[tuple[str, str, str]] = []
    databases = [home / "state.db"]
    profiles = home / "profiles"
    if profiles.is_dir():
        databases.extend(
            path / "state.db"
            for path in sorted(profiles.iterdir())
            if path.is_dir() and path.name not in SKIP_PROFILES
        )
    for db in databases:
        if not db.is_file():
            continue
        try:
            with _read_conn(db) as connection:
                columns = _columns(connection, "messages")
                if "id" not in columns or "content" not in columns or "role" not in columns:
                    continue
                rows = connection.execute(
                    "select m.id, m.content, ifnull(s.thread_id, '') "
                    "from messages m left join sessions s on s.id = m.session_id "
                    "where m.role = 'user' and (m.content like '/novoagente%' or m.content like '/v4%' or m.content like '/flash%' or m.content like '/hydrogen%') "
                    "order by m.id"
                ).fetchall()
        except sqlite3.Error:
            continue
        for row_id, content, thread_id in rows:
            text = str(content or "").strip()
            lowered = text.lower()
            if not (
                lowered.startswith("/novoagente")
                or lowered.startswith("/v4")
                or lowered.startswith("/flash")
                or lowered.startswith("/hydrogen")
            ):
                continue
            found.append((f"{db.parent.name}:{row_id}", text, str(thread_id or "")))
    return found


def db_for_profile(home: Path, profile: str) -> Path:
    if profile in {"", "default"}:
        return home / "state.db"
    if profile in SKIP_PROFILES or not _PROFILE_RE.fullmatch(profile):
        raise ValueError("invalid profile")
    return home / "profiles" / profile / "state.db"


def parse_composite(composite: str) -> tuple[str, str]:
    """Split ``profile:session_id``. Rejects path characters and the captain profile."""
    text = (composite or "").strip()
    if text.count(":") != 1:
        raise ValueError("invalid session")
    profile, session_id = text.split(":", 1)
    if profile in SKIP_PROFILES or not _PROFILE_RE.fullmatch(profile) or not _SESSION_RE.fullmatch(session_id):
        raise ValueError("invalid session")
    return profile, session_id


def composite_id(profile: str, session_id: str) -> str:
    return f"{profile}:{session_id}"


def source_badge(source: str, session_id: str) -> str:
    src = (source or "").strip().lower()
    sid = (session_id or "").strip().lower()
    if src == "telegram":
        return "telegram"
    if src in {"api", "api_server"} or sid.startswith("api-"):
        return "api"
    if src in {"panel", "swarm", "web"} or sid.startswith("swarm-"):
        return "panel"
    if src in {"oneshot", "cli", "local"} or sid.startswith("local-"):
        return "cli"
    if src:
        return "other"
    return "panel" if sid.startswith("swarm-") else "cli"


def iter_profile_dbs(home: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    default = home / "state.db"
    if default.is_file():
        found.append(("default", default))
    profiles = home / "profiles"
    if not profiles.is_dir():
        return found
    for path in sorted(profiles.iterdir()):
        if not path.is_dir() or path.is_symlink():
            continue
        name = path.name
        if name in SKIP_PROFILES or not _PROFILE_RE.fullmatch(name):
            continue
        db = path / "state.db"
        if db.is_file() and not db.is_symlink():
            found.append((name, db))
    return found


def _keys_path(home: Path) -> Path:
    return home / "swarm-bot" / "turn-keys.json"


def _load_keys(home: Path) -> dict:
    path = _keys_path(home)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _remember_key(home: Path, key: str, session_id: str, message_id: str) -> None:
    if not key or not message_id:
        return
    path = _keys_path(home)
    data = _load_keys(home)
    data[key] = {"session_id": session_id, "message_id": str(message_id)}
    if len(data) > 5000:
        for old in list(data)[: len(data) - 5000]:
            data.pop(old, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        return


def find_idempotent_turn(home: Path | None, db: Path, session_id: str, key: str) -> dict[str, str] | None:
    """Return the assistant row already stored for this idempotency key, if any."""
    key = (key or "").strip()
    if not key or not db.is_file() or not session_id:
        return None
    try:
        with _read_conn(db) as connection:
            columns = _columns(connection, "messages")
            assistant_id = ""
            if "platform_message_id" in columns and "id" in columns:
                row = connection.execute(
                    "select id, role from messages where session_id = ? and platform_message_id = ? order by id asc limit 1",
                    (session_id, key),
                ).fetchone()
                if row and str(row[1]) == "assistant":
                    assistant_id = str(row[0])
                elif row:
                    nxt = connection.execute(
                        "select id from messages where session_id = ? and role = 'assistant' and id > ? order by id asc limit 1",
                        (session_id, int(row[0])),
                    ).fetchone()
                    if nxt:
                        assistant_id = str(nxt[0])
            if not assistant_id and home is not None:
                saved = _load_keys(home).get(key)
                if isinstance(saved, dict) and str(saved.get("session_id") or "") == session_id:
                    assistant_id = str(saved.get("message_id") or "")
            if not assistant_id.isdigit():
                return None
            content = connection.execute(
                "select content from messages where id = ? and session_id = ? and role = 'assistant'",
                (int(assistant_id), session_id),
            ).fetchone()
    except (sqlite3.Error, ValueError):
        return None
    if not content:
        return None
    return {"message_id": assistant_id, "assistant": str(content[0] or "")}


def _upsert_session(connection: sqlite3.Connection, session_id: str, *, source: str, profile_name: str, stamp: float) -> None:
    tables = {str(row[0]) for row in connection.execute("select name from sqlite_master where type='table'")}
    if "sessions" not in tables:
        return
    columns = _columns(connection, "sessions")
    if "id" not in columns:
        return
    message_columns = _columns(connection, "messages")
    active = "and ifnull(active, 1) = 1" if "active" in message_columns else ""
    count_row = connection.execute(
        f"select count(*) from messages where session_id = ? and role in ('user', 'assistant') {active}",
        (session_id,),
    ).fetchone()
    count = int(count_row[0] if count_row else 0)
    found = connection.execute("select id from sessions where id = ?", (session_id,)).fetchone()
    if found:
        updates: dict[str, object] = {}
        if "message_count" in columns:
            updates["message_count"] = count
        if "last_activity_at" in columns:
            updates["last_activity_at"] = stamp
        if "profile_name" in columns and profile_name:
            current = connection.execute("select profile_name from sessions where id = ?", (session_id,)).fetchone()
            if current and not str(current[0] or "").strip():
                updates["profile_name"] = profile_name
        if not updates:
            return
        assignments = ", ".join(f"{name} = ?" for name in updates)
        connection.execute(
            f"update sessions set {assignments} where id = ?",
            (*updates.values(), session_id),
        )
        return
    payload: dict[str, object] = {
        "id": session_id,
        "source": source or "panel",
        "created_source": source or "panel",
        "profile_name": profile_name,
        "message_count": count,
        "started_at": stamp,
        "last_activity_at": stamp,
    }
    names = [name for name in payload if name in columns]
    connection.execute(
        f"insert into sessions ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
        tuple(payload[name] for name in names),
    )


def _preview(text: str, limit: int = 140) -> str:
    from hermes_swarm.dsml import preview_text

    collapsed = preview_text(text)
    if len(collapsed) > limit:
        return collapsed[: limit - 1].rstrip() + "…"
    return collapsed


def _scan_database(db: Path, profile: str) -> list[dict[str, object]]:
    if profile in SKIP_PROFILES or not _PROFILE_RE.fullmatch(profile) or not db.is_file():
        return []
    try:
        with _read_conn(db) as connection:
            tables = {str(row[0]) for row in connection.execute("select name from sqlite_master where type='table'")}
            if "messages" not in tables:
                return []
            columns = _columns(connection, "messages")
            if "session_id" not in columns or "role" not in columns or "content" not in columns or "id" not in columns:
                return []
            active = "and ifnull(active, 1) = 1" if "active" in columns else ""
            stamp_expr = "max(timestamp)" if "timestamp" in columns else "0"
            stats = connection.execute(
                f"select session_id, count(*), {stamp_expr} from messages "
                f"where role in ('user', 'assistant') {active} and session_id is not null and session_id != '' "
                "group by session_id",
            ).fetchall()
            previews = {
                str(session_id): str(content or "")
                for session_id, content in connection.execute(
                    f"select session_id, content from messages where role = 'user' {active} and id in ("
                    f"select min(id) from messages where role = 'user' {active} group by session_id)"
                ).fetchall()
            }
            meta: dict[str, dict[str, str]] = {}
            if "sessions" in tables:
                session_columns = _columns(connection, "sessions")
                if "id" in session_columns:
                    source_expr = "ifnull(source, '')" if "source" in session_columns else "''"
                    thread_expr = "ifnull(thread_id, '')" if "thread_id" in session_columns else "''"
                    for session_id, source, thread_id in connection.execute(
                        f"select id, {source_expr}, {thread_expr} from sessions"
                    ):
                        meta[str(session_id)] = {"source": str(source or ""), "thread_id": str(thread_id or "")}
    except sqlite3.Error:
        return []
    rows: list[dict[str, object]] = []
    for session_id, count, stamp in stats:
        sid = str(session_id or "")
        if not _SESSION_RE.fullmatch(sid):
            continue
        info = meta.get(sid, {"source": "", "thread_id": ""})
        preview = _preview(previews.get(sid, ""))
        try:
            last_activity = float(stamp or 0)
        except (TypeError, ValueError):
            last_activity = 0.0
        rows.append(
            {
                "id": composite_id(profile, sid),
                "profile": profile,
                "session_id": sid,
                "source": info["source"],
                "thread_id": info["thread_id"],
                "badge": source_badge(info["source"], sid),
                "preview": preview,
                "title": preview[:80] if preview else sid,
                "message_count": int(count or 0),
                "last_activity": last_activity,
                "orphan": sid not in meta,
            }
        )
    return rows


def _canonical_map(home: Path, agents: list[Agent]) -> dict[str, tuple[str, str]]:
    mapped: dict[str, tuple[str, str]] = {}
    for agent in agents:
        if agent.id in SKIP_PROFILES or agent.archived:
            continue
        try:
            mapped[agent.id] = resolve_chat_target(home, agent)
        except (OSError, sqlite3.Error):
            continue
    return mapped


def list_sessions(home: Path, agent_id: str | None = None, agents: list[Agent] | None = None) -> list[dict[str, object]]:
    """Every stored conversation except the captain profile.

    Counts and timestamps come from ``messages``. ``sessions.message_count`` is
    ignored because Telegram and panel inserts leave it stale. Sessions that
    have messages but no ``sessions`` row are included.
    """
    if agent_id in SKIP_PROFILES:
        return []
    roster = [agent for agent in (agents or []) if agent.id not in SKIP_PROFILES and not agent.archived]
    canonical = _canonical_map(home, roster)
    by_topic = {agent.topic_id: agent.id for agent in roster if agent.topic_id}
    by_swarm = {f"swarm-{agent.id}": agent.id for agent in roster}
    by_swarm.update({f"swarm-panel-{agent.id}": agent.id for agent in roster})
    rows: list[dict[str, object]] = []
    for profile, db in iter_profile_dbs(home):
        for item in _scan_database(db, profile):
            session_id = str(item["session_id"])
            thread_id = str(item.get("thread_id") or "")
            owner = ""
            is_canonical = False
            for candidate, (cand_profile, cand_session) in canonical.items():
                if cand_profile == profile and cand_session == session_id:
                    owner = candidate
                    is_canonical = True
                    break
            if not owner:
                owner = by_swarm.get(session_id, "")
            if not owner and thread_id:
                owner = by_topic.get(thread_id, "")
            if not owner:
                for agent in roster:
                    if api_profile(agent.id) == profile and (profile != "default" or agent.id == "general"):
                        owner = agent.id
                        break
            if owner in SKIP_PROFILES:
                continue
            if agent_id and owner != agent_id:
                continue
            item["agent"] = owner
            item["canonical"] = is_canonical
            item.pop("thread_id", None)
            item.pop("orphan", None)
            rows.append(item)
    rows.sort(key=lambda item: (float(item.get("last_activity") or 0), str(item.get("id") or "")), reverse=True)
    return rows


def _trim_turns(turns: list[dict[str, str]], budget: int) -> list[dict[str, str]]:
    kept = [dict(item) for item in turns if str(item.get("text") or "").strip()]
    def size(rows: list[dict[str, str]]) -> int:
        return sum(len(row.get("text") or "") for row in rows)

    while len(kept) > 1 and size(kept) > budget:
        kept.pop(0)
    if kept and size(kept) > budget:
        text = kept[-1].get("text") or ""
        kept[-1]["text"] = text[-budget:]
    return kept


def context_for(
    home: Path,
    agent: Agent,
    *,
    budget_chars: int = 24000,
    peer_budget_chars: int = 1500,
    turn_limit: int = 14,
    agents: list[Agent] | None = None,
) -> dict[str, object]:
    """Canonical-thread turns plus a capped digest of other agents.

    The captain profile is never read. The digest is rebuilt on each call from
    stored turns, so channels that share a canonical thread accumulate, and
    other agents contribute only up to ``peer_budget_chars``.
    """
    profile, session_id = resolve_chat_target(home, agent)
    if agent.id in SKIP_PROFILES or profile in SKIP_PROFILES:
        return {"profile": profile, "session": session_id, "turns": [], "peer_digest": ""}
    from hermes_swarm.prompt_budget import history_turns, peer_chars

    limit = history_turns() if turn_limit == 14 else max(1, int(turn_limit))
    turns = _trim_turns(
        read_transcript(db_for_profile(home, profile), session_id, limit=limit),
        max(0, budget_chars),
    )
    peer_budget = peer_chars(peer_budget_chars)
    digest = ""
    roster = [item for item in (agents or []) if item.id not in SKIP_PROFILES and not item.archived and item.id != agent.id]
    if peer_budget and roster:
        latest: dict[str, float] = {}
        for row in list_sessions(home, agents=roster + [agent]):
            if row.get("canonical") and row.get("agent"):
                latest[str(row["agent"])] = float(row.get("last_activity") or 0)
        lines: list[str] = []
        used = 0
        for other in sorted(roster, key=lambda item: latest.get(item.id, 0), reverse=True):
            other_profile, other_session = resolve_chat_target(home, other)
            if other_profile in SKIP_PROFILES:
                continue
            recent = read_transcript(db_for_profile(home, other_profile), other_session, limit=2)
            if not recent:
                continue
            snippet = " | ".join(
                f"{item['role']}: {' '.join(item['text'].split())[:280]}" for item in recent
            )
            line = f"[{other.id}] {snippet}"[:_PEER_LINE]
            if used + len(line) > peer_budget:
                remain = peer_budget - used
                if remain < 40:
                    break
                lines.append(line[:remain].rstrip())
                break
            lines.append(line)
            used += len(line) + 1
        digest = "\n".join(lines)
    return {"profile": profile, "session": session_id, "turns": turns, "peer_digest": digest}


def _turn_pairs(db: Path, session_id: str) -> list[tuple[str, str, str]]:
    if not db.is_file() or not session_id:
        return []
    try:
        with _read_conn(db) as connection:
            columns = _columns(connection, "messages")
            if "id" not in columns or "content" not in columns:
                return []
            active = "and ifnull(active, 1) = 1" if "active" in columns else ""
            rows = connection.execute(
                f"select id, role, content from messages where session_id = ? and role in ('user', 'assistant') {active} order by id",
                (session_id,),
            ).fetchall()
    except sqlite3.Error:
        return []
    pairs: list[tuple[str, str, str]] = []
    pending: tuple[str, str] | None = None
    for message_id, role, content in rows:
        text = str(content or "").strip()
        if not text:
            continue
        if role == "user":
            pending = (str(message_id), text)
        elif role == "assistant" and pending is not None:
            pairs.append((pending[0], pending[1], text))
            pending = None
    return pairs


def _message_count(db: Path, session_id: str) -> int:
    if not db.is_file():
        return 0
    try:
        with _read_conn(db) as connection:
            columns = _columns(connection, "messages")
            active = "and ifnull(active, 1) = 1" if "active" in columns else ""
            row = connection.execute(
                f"select count(*) from messages where session_id = ? and role in ('user', 'assistant') {active}",
                (session_id,),
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] if row else 0)


def import_external_turns(home: Path, agents: list[Agent]) -> dict[str, int]:
    """Copy CLI and API turns into each agent's canonical thread.

    Idempotent: each source message uses ``backfill:<profile>:<session>:<id>``.
    A second run inserts nothing. Telegram topics are already the canonical
    thread when one exists, so they are not copied. The captain profile is skipped.
    """
    inserted = 0
    skipped = 0
    roster = [agent for agent in agents if agent.id not in SKIP_PROFILES and not agent.archived]
    for agent in roster:
        profile, canonical = resolve_chat_target(home, agent)
        if profile in SKIP_PROFILES:
            continue
        try:
            dest = db_for_profile(home, profile)
        except ValueError:
            continue
        if not dest.is_file():
            continue
        for item in list_sessions(home, agent_id=agent.id, agents=roster):
            if item.get("canonical") or item.get("badge") not in {"cli", "api"}:
                continue
            src_profile = str(item.get("profile") or "")
            src_session = str(item.get("session_id") or "")
            try:
                src_db = db_for_profile(home, src_profile)
            except ValueError:
                continue
            for user_id, user_text, assistant_text in _turn_pairs(src_db, src_session):
                key = f"backfill:{src_profile}:{src_session}:{user_id}"
                before = _message_count(dest, canonical)
                append_turn(
                    dest,
                    canonical,
                    user_text,
                    assistant_text,
                    home=home,
                    agent_id=agent.id,
                    platform_message_id=key,
                    session_source="panel",
                    profile_name=profile,
                )
                if _message_count(dest, canonical) > before:
                    inserted += 1
                else:
                    skipped += 1
    return {"inserted_turns": inserted, "skipped": skipped}



# --- Panel conversation registry ---------------------------------------------
_PANEL_REG_LOCK = threading.Lock()
PANEL_CHAT_DEFAULT_TITLE = "New chat"


def _panel_registry_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "panel-conversations.json"


def _load_panel_registry(home: Path) -> dict:
    path = _panel_registry_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_panel_registry(home: Path, data: dict) -> None:
    path = _panel_registry_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def panel_conversations(home: Path | None, agent_id: str) -> dict[str, dict]:
    if home is None:
        return {}
    rows = _load_panel_registry(Path(home)).get(agent_id)
    return dict(rows) if isinstance(rows, dict) else {}


def is_registered_panel_chat(home: Path | None, agent_id: str, session_id: str) -> bool:
    return is_panel_chat_session(session_id, agent_id) and session_id in panel_conversations(home, agent_id)


def _clean_title(title: str, fallback: str = PANEL_CHAT_DEFAULT_TITLE) -> str:
    text = " ".join(str(title or "").split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:80] or fallback


def _ensure_session_row(db: Path, session_id: str, profile_name: str) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _write_conn(db) as connection:
            tables = {str(row[0]) for row in connection.execute("select name from sqlite_master where type='table'")}
            if "sessions" not in tables:
                return
            _upsert_session(connection, session_id, source="panel", profile_name=profile_name, stamp=time.time())
            connection.commit()
    except sqlite3.Error:
        return


def create_panel_conversation(home: Path, agent: Agent, title: str = "") -> dict:
    agent_id = agent.id
    profile = api_profile(agent_id)
    safe_agent = re.sub(r"[^a-z0-9-]", "-", agent_id.lower()).strip("-") or "general"
    session_id = f"{PANEL_CHAT_PREFIX}{safe_agent}-{uuid.uuid4().hex[:10]}"
    now = time.time()
    clean = _clean_title(title)
    with _PANEL_REG_LOCK:
        data = _load_panel_registry(Path(home))
        rows = data.setdefault(agent_id, {})
        rows[session_id] = {"title": clean, "auto_title": not bool(str(title or "").strip()), "created_at": now, "updated_at": now}
        _save_panel_registry(Path(home), data)
    _ensure_session_row(db_for_profile(Path(home), profile), session_id, profile)
    return {
        "ok": True,
        "id": composite_id(profile, session_id),
        "session_id": session_id,
        "profile": profile,
        "title": clean,
        "agent": agent_id,
        "source": "panel",
        "badge": "panel",
        "canonical": False,
        "managed": True,
        "deletable": True,
        "message_count": 0,
        "preview": "",
        "last_activity": now,
        "updated_at": now,
    }


def _split_panel_conversation(home: Path, agent: Agent, composite: str) -> tuple[str, str]:
    profile, session_id = parse_composite(composite)
    if profile != api_profile(agent.id) or not is_registered_panel_chat(home, agent.id, session_id):
        raise ValueError("conversation not found")
    return profile, session_id


def _is_main_conversation_ref(home: Path, agent: Agent, composite: str) -> bool:
    text = str(composite or "").strip()
    if not text or text.lower() in {"main", "canonical"}:
        return True
    try:
        profile, session_id = parse_composite(text)
    except ValueError:
        return False
    if profile != api_profile(agent.id) or is_panel_chat_session(session_id, agent.id):
        return False
    _canonical_profile, canonical_session = _canonical_target(home, agent)
    return session_id in {canonical_session, f"swarm-{agent.id}", f"swarm-panel-{agent.id}"}


def rename_panel_conversation(home: Path, agent: Agent, composite: str, title: str) -> dict:
    if _is_main_conversation_ref(home, agent, composite):
        return rename_main_conversation(Path(home), agent, title)
    _profile, session_id = _split_panel_conversation(home, agent, composite)
    clean = _clean_title(title, "")
    if not clean:
        raise ValueError("title is required")
    with _PANEL_REG_LOCK:
        data = _load_panel_registry(Path(home))
        row = data.get(agent.id, {}).get(session_id)
        if not isinstance(row, dict):
            raise ValueError("conversation not found")
        row["title"] = clean
        row["auto_title"] = False
        row["renamed"] = True
        row["updated_at"] = time.time()
        _save_panel_registry(Path(home), data)
    return {"ok": True, "id": composite, "title": clean, "agent": agent.id}


def delete_panel_conversation(home: Path, agent: Agent, composite: str) -> dict:
    text = str(composite or "").strip()
    if not text:
        raise ValueError("Main conversation cannot be deleted")
    try:
        profile, session_id = parse_composite(text)
    except ValueError as exc:
        raise ValueError("invalid conversation") from exc
    canonical_profile, canonical_session = _canonical_target(home, agent)
    if session_id in {canonical_session, f"swarm-{agent.id}", f"swarm-panel-{agent.id}"} or not is_panel_chat_session(session_id, agent.id):
        raise ValueError("Main conversation cannot be deleted")
    if profile != api_profile(agent.id) or not is_registered_panel_chat(home, agent.id, session_id):
        raise ValueError("conversation not found")
    db = db_for_profile(Path(home), profile)
    removed = 0
    if db.is_file():
        try:
            with _write_conn(db) as connection:
                cols = _columns(connection, "messages")
                if "active" in cols:
                    cur = connection.execute("update messages set active = 0 where session_id = ?", (session_id,))
                else:
                    cur = connection.execute("delete from messages where session_id = ?", (session_id,))
                removed = int(cur.rowcount or 0)
                try:
                    connection.execute("savepoint drop_session")
                    connection.execute("delete from sessions where id = ?", (session_id,))
                    connection.execute("release drop_session")
                except sqlite3.Error:
                    connection.execute("rollback to drop_session")
                    connection.execute("release drop_session")
                connection.commit()
        except sqlite3.Error as exc:
            raise ValueError("could not delete conversation") from exc
    with _PANEL_REG_LOCK:
        data = _load_panel_registry(Path(home))
        (data.get(agent.id) or {}).pop(session_id, None)
        _save_panel_registry(Path(home), data)
    return {"ok": True, "id": text, "agent": agent.id, "removed_messages": removed}


def _canonical_target(home: Path | None, agent: Agent) -> tuple[str, str]:
    token = _PANEL_CONV.set(None)
    try:
        return resolve_chat_target(home, agent)
    finally:
        _PANEL_CONV.reset(token)


def note_panel_conversation_message(home: Path | None, agent_id: str, session_id: str, message: str) -> None:
    """Auto-title a fresh 'New chat' from its first user message (heuristic now, fast LLM after)."""
    if home is None or not is_panel_chat_session(session_id, agent_id):
        return
    pending: tuple[str, str] | None = None
    try:
        with _PANEL_REG_LOCK:
            data = _load_panel_registry(Path(home))
            row = (data.get(agent_id) or {}).get(session_id)
            if not isinstance(row, dict):
                return
            row["updated_at"] = time.time()
            untitled = row.get("auto_title", True) or is_generic_conversation_title(row.get("title", ""))
            if untitled and not row.get("renamed") and str(message or "").strip():
                title = heuristic_conversation_title(message)
                row["title"] = title
                row["auto_title"] = False
                row["auto_named"] = True
                pending = (title, str(message))
            _save_panel_registry(Path(home), data)
    except OSError:
        return
    if pending:
        schedule_llm_conversation_title(home, agent_id, session_id, pending[0], pending[1])


def merge_panel_conversations(home: Path | None, agent_id: str | None, rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Add managed panel chats (including empty ones) and titles to the conversation list."""
    if home is None:
        return rows
    registry = _load_panel_registry(Path(home))
    out = list(rows)
    for owner, chats in registry.items():
        if not isinstance(chats, dict) or (agent_id and owner != agent_id):
            continue
        profile = api_profile(owner)
        db = db_for_profile(Path(home), profile)
        for session_id, meta in chats.items():
            if not isinstance(meta, dict) or not is_panel_chat_session(session_id, owner):
                continue
            composite = composite_id(profile, session_id)
            existing = next((row for row in out if row.get("id") == composite), None)
            count = int(existing.get("message_count") or 0) if existing else 0
            last = float(existing.get("last_activity") or 0) if existing else 0.0
            preview = str(existing.get("preview") or "") if existing else ""
            if existing is None and db.is_file():
                try:
                    with _read_conn(db) as connection:
                        cols = _columns(connection, "messages")
                        active = "and ifnull(active, 1) = 1" if "active" in cols else ""
                        stat = connection.execute(
                            f"select count(*), max(timestamp) from messages where session_id = ? and role in ('user','assistant') {active}",
                            (session_id,),
                        ).fetchone()
                        count = int(stat[0] or 0) if stat else 0
                        last = float(stat[1] or 0) if stat and stat[1] else 0.0
                except sqlite3.Error:
                    pass
            title = str(meta.get("title") or PANEL_CHAT_DEFAULT_TITLE)
            item = existing if existing is not None else {}
            item.update(
                {
                    "id": composite,
                    "profile": profile,
                    "session_id": session_id,
                    "source": "panel",
                    "badge": "panel",
                    "preview": preview,
                    "title": title,
                    "message_count": count,
                    "last_activity": max(last, float(meta.get("created_at") or 0)) if count == 0 else last,
                    "updated_at": float(meta.get("updated_at") or 0),
                    "created_at": float(meta.get("created_at") or 0),
                    "agent": owner,
                    "canonical": False,
                    "managed": True,
                    "deletable": True,
                }
            )
            if existing is None:
                out.append(item)
    for row in out:
        owner = str(row.get("agent") or "")
        if row.get("canonical") and owner and owner in registry:
            meta = registry.get(owner, {}).get(MAIN_TITLE_KEY) if isinstance(registry.get(owner), dict) else None
            if isinstance(meta, dict) and str(meta.get("title") or "").strip():
                row["title"] = str(meta["title"])
                row["renamable"] = True
    managed = [row for row in out if row.get("managed")]
    rest = [row for row in out if not row.get("managed")]
    managed.sort(key=lambda row: float(row.get("last_activity") or 0), reverse=True)
    # Main conversation first, then user-created chats, then older history.
    head = [row for row in rest if row.get("canonical")]
    tail = [row for row in rest if not row.get("canonical")]
    return head + managed + tail


# ---------------------------------------------------------------- chat titles
# Short topic titles for panel chats: an instant offline heuristic, then an
# optional fast LLM refinement in the background (never delays the turn).
MAIN_TITLE_KEY = "@main"
TITLE_LLM_TIMEOUT_SECONDS = 6.0
_TITLE_GENERIC = {"", "new chat", "main conversation", "main"}
_TITLE_LEAD_RE = re.compile(
    r"^(?:(?:please|por favor|ok|okay|hey|hi|oi|ol[a\u00e1]|agora|now|then|ent[a\u00e3]o|and|e|also|tamb[e\u00e9]m|"
    r"can you|could you|would you|pode|poderia|consegue|voc[e\u00ea] pode|"
    r"i want(?: you)?(?: to)?|i need(?: you)?(?: to)?|i'd like(?: you)?(?: to)?|"
    r"eu quero(?: que)?(?: voc[e\u00ea])?|quero(?: que)?(?: voc[e\u00ea])?|queria|gostaria(?: que)?|"
    r"let'?s|vamos|me|pra mim|para mim)\b[\s,:!.-]*)+",
    re.IGNORECASE,
)
_TITLE_REFUSAL_RE = re.compile(
    r"(?:i['\u2019]?m sorry|i am sorry|i can['\u2019]?t|i cannot|can'?t help|cannot help|unable to|not able to|desculpe|n[a\u00e3]o posso|n[a\u00e3]o consigo|sinto muito)",
    re.IGNORECASE,
)
_TITLE_TRAIL_STOP = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "no", "na", "com", "para", "pra", "por",
    "que", "um", "uma", "the", "an", "of", "and", "in", "on", "with", "for", "to", "at", "by", "or", "del", "ao", "aos", "à", "às", "pelo", "pela", "dum", "duma",
}


def is_generic_conversation_title(title: str) -> bool:
    return " ".join(str(title or "").split()).strip().lower() in _TITLE_GENERIC


def heuristic_conversation_title(message: str, max_words: int = 6) -> str:
    """3-6 word title from the first prompt, without any network call."""
    text = " ".join(str(message or "").split())
    text = re.sub(r"https?://\S+", " ", text)
    text = "".join(ch for ch in text if ch.isprintable())
    # First clause only: stop at sentence end or a strong separator.
    clause = re.split(r"(?<=[.!?;])\s+|\s[\u2014\u2013-]\s|:\s|\n", text, maxsplit=1)[0]
    clause = clause.strip(" \t\"'`*#>-")
    if ":" in text and len(clause.split()) <= 6:
        rest = text.split(":", 1)[1].strip()
        rest = re.split(r"(?<=[.!?;])\s+", rest, maxsplit=1)[0].strip()
        if len(rest.split()) >= 3:
            clause = rest
    stripped = _TITLE_LEAD_RE.sub("", clause).strip()
    if len(stripped.split()) >= 2:
        clause = stripped
    words = [w.strip("\"'`()[]{}") for w in clause.split()]
    words = [w for w in words if w]
    if len(words) > max_words:
        cut = words[:max_words]
        # Prefer ending on a comma boundary when it still leaves >= 3 words.
        for i in range(len(cut) - 1, 2, -1):
            if cut[i - 1].endswith(","):
                cut = cut[:i]
                break
        words = cut
    words = [w.rstrip(",.;:!?") for w in words]
    while len(words) > 2 and words[-1].lower() in _TITLE_TRAIL_STOP:
        words.pop()
    words = [w for w in words if w]
    if not words:
        return PANEL_CHAT_DEFAULT_TITLE
    title = " ".join(words)
    title = title[:1].upper() + title[1:]
    return _clean_title(title[:60])


def _title_llm_key(home: Path | None) -> str:
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if key or home is None:
        return key
    for candidate in (Path(home) / "secrets" / "groq-api-key",):
        try:
            if candidate.is_file():
                key = candidate.read_text(encoding="utf-8").strip()
                if key:
                    return key
        except OSError:
            pass
    try:
        for line in (Path(home) / ".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("GROQ_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def llm_conversation_title(home: Path | None, message: str, *, timeout: float = TITLE_LLM_TIMEOUT_SECONDS) -> str:
    """Ask a fast hosted model for a 3-6 word title. Returns '' on any failure."""
    import urllib.request

    key = _title_llm_key(home)
    text = " ".join(str(message or "").split())[:1200]
    if not key or not text:
        return ""
    model = os.environ.get("HERDZ_TITLE_MODEL", "").strip() or "openai/gpt-oss-20b"
    body = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 200,
        "reasoning_effort": "low",
        "messages": [
            {
                "role": "system",
                "content": (
                    "You name chat conversations. Reply with ONLY a short title of 3 to 6 words that describes "
                    "the topic of the user's first message. Use the same language as the user. "
                    "No quotes, no trailing punctuation, no explanations."
                ),
            },
            {"role": "user", "content": text},
        ],
    }
    request = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "herdz-titles/1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        out = str(payload["choices"][0]["message"]["content"] or "")
    except Exception:
        return ""
    out = out.strip().splitlines()[0] if out.strip() else ""
    out = re.sub(r"^(?:title|t[i\u00ed]tulo)\s*:\s*", "", out.strip(), flags=re.IGNORECASE)
    out = out.strip().strip('"\'`*').strip().rstrip(".!?:;,")
    words = out.split()
    if _TITLE_REFUSAL_RE.search(out):
        return ""
    if not words or len(words) > 8 or len(out) > 70 or is_generic_conversation_title(out):
        return ""
    if len(words) > 6:
        out = " ".join(words[:6])
    return _clean_title(out, "")


def _title_row_key(session_id: str) -> str:
    return MAIN_TITLE_KEY if not session_id or session_id == MAIN_TITLE_KEY else session_id


def apply_llm_conversation_title(home: Path | None, agent_id: str, key: str, expected: str, title: str) -> bool:
    """Store the LLM title only if the user has not renamed the chat meanwhile."""
    if home is None or not title:
        return False
    try:
        with _PANEL_REG_LOCK:
            data = _load_panel_registry(Path(home))
            row = (data.get(agent_id) or {}).get(key)
            if not isinstance(row, dict) or row.get("renamed"):
                return False
            if str(row.get("title") or "") != expected or not row.get("auto_named"):
                return False
            row["title"] = title
            row["llm_title"] = True
            row["updated_at"] = time.time()
            _save_panel_registry(Path(home), data)
        return True
    except OSError:
        return False


def schedule_llm_conversation_title(home: Path | None, agent_id: str, key: str, expected: str, message: str) -> None:
    if home is None or os.environ.get("HERDZ_TITLE_LLM", "1").strip() in {"0", "false", "off"}:
        return
    if not _title_llm_key(home):
        return

    def run() -> None:
        title = llm_conversation_title(home, message)
        if title and title != expected:
            apply_llm_conversation_title(home, agent_id, key, expected, title)

    threading.Thread(target=run, name="herdz-chat-title", daemon=True).start()


def _first_user_message(home: Path, agent: Agent) -> str:
    try:
        profile, session_id = _canonical_target(home, agent)
        db = db_for_profile(Path(home), profile)
        if not db.is_file():
            return ""
        with _read_conn(db) as connection:
            cols = _columns(connection, "messages")
            active = "and ifnull(active, 1) = 1" if "active" in cols else ""
            rows = connection.execute(
                f"select content from messages where session_id = ? and role = 'user' {active} order by id limit 20",
                (session_id,),
            ).fetchall()
    except sqlite3.Error:
        return ""
    for row in rows:
        text = str(row[0] or "").strip()
        if text:
            return text
    return ""


def main_conversation_title(home: Path | None, agent: Agent, *, derive: bool = True) -> str:
    """Title of the bot's main conversation: stored name, else derived from its first prompt."""
    if home is None:
        return ""
    row = panel_conversations(home, agent.id).get(MAIN_TITLE_KEY)
    if isinstance(row, dict) and str(row.get("title") or "").strip():
        return str(row["title"])
    if not derive:
        return ""
    first = _first_user_message(Path(home), agent)
    if not first:
        return ""
    title = heuristic_conversation_title(first)
    try:
        with _PANEL_REG_LOCK:
            data = _load_panel_registry(Path(home))
            rows = data.setdefault(agent.id, {})
            if not isinstance(rows.get(MAIN_TITLE_KEY), dict):
                rows[MAIN_TITLE_KEY] = {"title": title, "auto_named": True, "created_at": time.time(), "updated_at": time.time()}
                _save_panel_registry(Path(home), data)
            else:
                title = str(rows[MAIN_TITLE_KEY].get("title") or title)
    except OSError:
        pass
    return title


def note_main_conversation_message(home: Path | None, agent: Agent, message: str) -> None:
    """Auto-name the main conversation from its first prompt when it has no title yet."""
    if home is None or not str(message or "").strip():
        return
    try:
        row = panel_conversations(home, agent.id).get(MAIN_TITLE_KEY)
        if isinstance(row, dict) and (row.get("renamed") or not is_generic_conversation_title(row.get("title", ""))):
            return
        source = _first_user_message(Path(home), agent) or str(message)
        title = heuristic_conversation_title(source)
        with _PANEL_REG_LOCK:
            data = _load_panel_registry(Path(home))
            rows = data.setdefault(agent.id, {})
            current = rows.get(MAIN_TITLE_KEY)
            if isinstance(current, dict) and (current.get("renamed") or not is_generic_conversation_title(current.get("title", ""))):
                return
            rows[MAIN_TITLE_KEY] = {"title": title, "auto_named": True, "created_at": time.time(), "updated_at": time.time()}
            _save_panel_registry(Path(home), data)
        schedule_llm_conversation_title(home, agent.id, MAIN_TITLE_KEY, title, source)
    except OSError:
        return


def rename_main_conversation(home: Path, agent: Agent, title: str) -> dict:
    clean = _clean_title(title, "")
    if not clean:
        raise ValueError("title is required")
    with _PANEL_REG_LOCK:
        data = _load_panel_registry(Path(home))
        rows = data.setdefault(agent.id, {})
        row = rows.get(MAIN_TITLE_KEY) if isinstance(rows.get(MAIN_TITLE_KEY), dict) else {}
        row.update({"title": clean, "renamed": True, "auto_named": False, "updated_at": time.time()})
        rows[MAIN_TITLE_KEY] = row
        _save_panel_registry(Path(home), data)
    return {"ok": True, "id": "", "title": clean, "agent": agent.id, "canonical": True}
