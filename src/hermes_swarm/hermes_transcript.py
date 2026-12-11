"""Panel transcripts live in the Hermes profile state.db.

The browser does not keep a copy. A Telegram topic and the panel agent that
owns that topic read and write the same session row.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from hermes_swarm.bot_agents import Agent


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


def find_thread_session(db: Path, thread_id: str) -> str:
    if not thread_id.isdigit() or not db.is_file():
        return ""
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = connection.execute(
                "select id from sessions where source = 'telegram' and thread_id = ? order by last_activity_at desc limit 1",
                (thread_id,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def resolve_chat_target(home: Path | None, agent: Agent) -> tuple[str, str]:
    """Profile API name and the Hermes session id for this agent.

    A Telegram topic that already has a row wins, so the panel does not open
    a second conversation.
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
    text = " ".join(lines[-1]["text"].split())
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
        connection = sqlite3.connect(db)
        try:
            columns = _columns(connection, "messages")
            if "content" not in columns:
                return False
            cur = connection.execute(
                f"update messages set content = ? where id = ? and session_id = ? and role = 'assistant'",
                (assistant_text.strip(), int(assistant_message_id), session_id),
            )
            connection.commit()
            return cur.rowcount > 0
        finally:
            connection.close()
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
        connection = sqlite3.connect(db)
        try:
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
        finally:
            connection.close()
    except sqlite3.Error:
        return False


def deactivate_session_messages(db: Path, session_id: str) -> int:
    if not db.is_file() or not session_id:
        return 0
    try:
        connection = sqlite3.connect(db)
        try:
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
        finally:
            connection.close()
    except sqlite3.Error:
        return 0


def clear_panel_session_context(home: Path | None, agent: Agent) -> dict[str, object]:
    if home is None:
        raise ValueError("hermes home is not configured")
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


def delete_panel_message(home: Path | None, agent: Agent, message_id: str) -> dict[str, object]:
    """Remove one stored message from model context. Drops output files linked to that turn."""
    if home is None:
        raise ValueError("hermes home is not configured")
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
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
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
        finally:
            connection.close()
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
        connection = sqlite3.connect(db)
        try:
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
        finally:
            connection.close()
    except sqlite3.Error:
        return


def append_turn(
    db: Path,
    session_id: str,
    user_text: str,
    assistant_text: str,
    *,
    home: Path | None = None,
    agent_id: str = "",
    run_id: str = "",
) -> str:
    """Write a turn when the gateway has not already stored the same one."""
    if not db.is_file() or not session_id:
        return ""
    if run_id and home is not None and agent_id:
        existing = message_id_for_run(home, agent_id, run_id)
        if existing and update_assistant_turn(db, session_id, existing, assistant_text):
            return existing
    current = read_transcript(db, session_id)
    same_turn = (
        len(current) >= 2
        and current[-2]["role"] == "user"
        and current[-2]["text"] == user_text.strip()
        and current[-1]["role"] == "assistant"
        and current[-1]["text"] == assistant_text.strip()
    )
    if same_turn:
        try:
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = connection.execute(
                    "select id from messages where session_id = ? and role = 'assistant' order by id desc limit 1",
                    (session_id,),
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return ""
        return str(row[0]) if row else ""
    now = time.time()
    try:
        connection = sqlite3.connect(db)
        try:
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
                names = [name for name in payload if name in columns]
                connection.execute(
                    f"insert into messages ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
                    tuple(payload[name] for name in names),
                )
                if role == "assistant":
                    assistant_id = str(connection.execute("select last_insert_rowid()").fetchone()[0])

            insert("user", user_text, now)
            insert("assistant", assistant_text, now + 0.001)
            connection.commit()
            return assistant_id
        finally:
            connection.close()
    except sqlite3.Error:
        return ""
    return ""


def command_rows(home: Path) -> list[tuple[str, str, str]]:
    """User commands already stored by the gateway: key, text, thread id."""
    found: list[tuple[str, str, str]] = []
    databases = [home / "state.db"]
    profiles = home / "profiles"
    if profiles.is_dir():
        databases.extend(path / "state.db" for path in sorted(profiles.iterdir()) if path.is_dir())
    for db in databases:
        if not db.is_file():
            continue
        try:
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                columns = _columns(connection, "messages")
                if "id" not in columns or "content" not in columns or "role" not in columns:
                    continue
                rows = connection.execute(
                    "select m.id, m.content, ifnull(s.thread_id, '') "
                    "from messages m left join sessions s on s.id = m.session_id "
                    "where m.role = 'user' and (m.content like '/novoagente%' or m.content like '/v4%' or m.content like '/flash%' or m.content like '/hydrogen%') "
                    "order by m.id"
                ).fetchall()
            finally:
                connection.close()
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


def captao_rows(home: Path) -> list[dict[str, str]]:
    """User ``/captao`` lines the gateway stored, with the session sender when present."""
    found: list[dict[str, str]] = []
    databases = [home / "state.db"]
    profiles = home / "profiles"
    if profiles.is_dir():
        databases.extend(path / "state.db" for path in sorted(profiles.iterdir()) if path.is_dir())
    for db in databases:
        if not db.is_file():
            continue
        try:
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                tables = {str(row[0]) for row in connection.execute("select name from sqlite_master where type='table'")}
                if "messages" not in tables:
                    continue
                messages = _columns(connection, "messages")
                if "id" not in messages or "content" not in messages or "role" not in messages:
                    continue
                sessions = _columns(connection, "sessions") if "sessions" in tables else set()
                thread_sql = "ifnull(s.thread_id, '')" if "thread_id" in sessions else "''"
                user_sql = "ifnull(s.user_id, '')" if "user_id" in sessions else "''"
                chat_sql = "ifnull(s.chat_id, '')" if "chat_id" in sessions else "''"
                message_sql = "ifnull(m.platform_message_id, '')" if "platform_message_id" in messages else "''"
                join = "left join sessions s on s.id = m.session_id" if sessions else ""
                rows = connection.execute(
                    "select m.id, m.content, "
                    f"{thread_sql}, {user_sql}, {chat_sql}, {message_sql} "
                    "from messages m "
                    f"{join} "
                    "where m.role = 'user' and lower(m.content) like '/captao%' "
                    "order by m.id"
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            continue
        for row_id, content, thread_id, user_id, chat_id, message_id in rows:
            text = str(content or "").strip()
            if not text.lower().startswith("/captao"):
                continue
            found.append(
                {
                    "key": f"db:{db.parent.name}:{row_id}",
                    "text": text,
                    "thread_id": str(thread_id or ""),
                    "user_id": str(user_id or ""),
                    "chat_id": str(chat_id or ""),
                    "message_id": str(message_id or ""),
                }
            )
    return found


def db_for_profile(home: Path, profile: str) -> Path:
    if profile in {"", "default"}:
        return home / "state.db"
    return home / "profiles" / profile / "state.db"
