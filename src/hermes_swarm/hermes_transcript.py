"""Panel transcripts live in the Hermes profile state.db.

The browser does not keep a copy. A Telegram topic and the panel agent that
owns that topic read and write the same session row.
"""

from __future__ import annotations

import json
import os
import re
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


def panel_api_session(agent_id: str) -> str:
    """Session id for gateway runs. It is not a Telegram topic session.

    Admission rejects ``source=telegram`` rows with 409. The panel still
    shows that topic transcript and sends it as conversation history.
    """
    raw = (agent_id or "general").strip() or "general"
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", raw).strip("-") or "general"
    return f"swarm-panel-{safe}"[:160]


def resolve_chat_target(home: Path | None, agent: Agent) -> tuple[str, str]:
    """Profile API name and the session whose transcript the panel shows.

    A Telegram topic that already has a row wins for display. Runs use
    ``panel_api_session`` instead, because that row is not API-owned.
    """
    profile = api_profile(agent.id)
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
    if not deactivate_message(db, session_id, message_id):
        raise ValueError("message not found")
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
    return {"messages": lines, "has_more": len(rows) >= capped}


def read_transcript(db: Path, session_id: str, limit: int = 80) -> list[dict[str, str]]:
    page = read_transcript_page(db, session_id, limit=limit)
    messages = page.get("messages") if isinstance(page.get("messages"), list) else []
    return [{"role": str(item.get("role") or ""), "text": str(item.get("text") or "")} for item in messages if isinstance(item, dict)]


def bind_thread(db: Path, session_id: str, agent_id: str, chat_id: str, thread_id: str) -> None:
    """Attach a Hermes session row to the forum topic, when that row is ours to claim."""
    if not db.is_file() or not session_id or not thread_id.isdigit() or not chat_id:
        return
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
    peer_budget_chars: int = 8000,
    turn_limit: int = 40,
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
    turns = _trim_turns(
        read_transcript(db_for_profile(home, profile), session_id, limit=max(1, turn_limit)),
        max(0, budget_chars),
    )
    peer_budget = max(0, min(int(peer_budget_chars), 8000))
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
