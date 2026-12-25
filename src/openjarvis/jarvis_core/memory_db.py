"""Persistent SQLite long-term memory & activity log for JARVIS Core.

Stores:
- ``memories``: user preferences, personal facts, projects, notes (full CRUD + search)
- ``conversations`` / ``messages``: persistent chat history across restarts
- ``command_stats``: frequently used commands for quick access
- ``activity_log``: audit trail of every Windows automation operation
- ``pending_confirmations``: sensitive actions awaiting explicit user approval
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import uuid
from typing import Any

from openjarvis.jarvis_core.config import MEMORY_DB_PATH, OJ_DIR

_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    OJ_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(MEMORY_DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _LOCK:
        with _connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'fact',
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    importance INTEGER NOT NULL DEFAULT 3,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS command_stats (
                    command TEXT PRIMARY KEY,
                    count INTEGER NOT NULL DEFAULT 1,
                    last_used TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_confirmations (
                    token TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    description TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )


# ---------------------------------------------------------------------------
# Memories CRUD + lightweight semantic/keyword recall
# ---------------------------------------------------------------------------
def list_memories(category: str = "", query: str = "", limit: int = 100) -> list[dict[str, Any]]:
    init_db()
    sql = "SELECT id, category, title, content, importance, created_at, updated_at FROM memories"
    params: list[Any] = []
    clauses: list[str] = []
    if category:
        clauses.append("category = ?")
        params.append(category)
    if query.strip():
        q = f"%{query.strip()}%"
        clauses.append("(title LIKE ? OR content LIKE ? OR category LIKE ?)")
        params.extend([q, q, q])
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY importance DESC, updated_at DESC LIMIT ?"
    params.append(limit)
    with _LOCK, _connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def add_memory(content: str, category: str = "fact", title: str = "", importance: int = 3) -> dict[str, Any]:
    init_db()
    now = _utc_now()
    imp = max(1, min(5, int(importance)))
    with _LOCK, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO memories (category, title, content, importance, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (category.strip() or "fact", title.strip(), content.strip(), imp, now, now),
        )
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_memory(mem_id: int, content: str | None = None, category: str | None = None, title: str | None = None, importance: int | None = None) -> dict[str, Any] | None:
    init_db()
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        if row is None:
            return None
        new_content = content.strip() if content is not None else row["content"]
        new_cat = category.strip() if category is not None else row["category"]
        new_title = title.strip() if title is not None else row["title"]
        new_imp = max(1, min(5, int(importance))) if importance is not None else row["importance"]
        conn.execute(
            "UPDATE memories SET category=?, title=?, content=?, importance=?, updated_at=? WHERE id=?",
            (new_cat, new_title, new_content, new_imp, _utc_now(), mem_id),
        )
        updated = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        return dict(updated)


def delete_memory(mem_id: int) -> bool:
    init_db()
    with _LOCK, _connect() as conn:
        cur = conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
        return cur.rowcount > 0


def recall_relevant_memories(query: str, limit: int = 8) -> list[dict[str, Any]]:
    """Return high-importance + keyword-matched memories for prompt grounding."""
    all_mems = list_memories(limit=200)
    if not all_mems:
        return []
    tokens = {t for t in query.lower().split() if len(t) > 2}

    def score(m: dict[str, Any]) -> float:
        text = f"{m['title']} {m['content']} {m['category']}".lower()
        hits = sum(1 for tok in tokens if tok in text)
        return hits * 3.0 + float(m["importance"]) * 0.5

    ranked = sorted(all_mems, key=score, reverse=True)
    return ranked[:limit]


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------
def add_message(session_id: str, role: str, content: str, provider: str = "", sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    init_db()
    now = _utc_now()
    src_json = json.dumps(sources or [])
    with _LOCK, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO messages (session_id, role, content, provider, sources_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, role, content, provider, src_json, now),
        )
        return {
            "id": cur.lastrowid,
            "session_id": session_id,
            "role": role,
            "content": content,
            "provider": provider,
            "sources": sources or [],
            "created_at": now,
        }


def get_messages(session_id: str = "default", limit: int = 40) -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
    result = []
    for r in reversed(rows):
        try:
            srcs = json.loads(r["sources_json"])
        except Exception:
            srcs = []
        result.append(
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "provider": r["provider"],
                "sources": srcs,
                "created_at": r["created_at"],
            }
        )
    return result


def clear_messages(session_id: str = "default") -> int:
    init_db()
    with _LOCK, _connect() as conn:
        cur = conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        return cur.rowcount


# ---------------------------------------------------------------------------
# Frequent commands & Activity log
# ---------------------------------------------------------------------------
def record_command_usage(command: str) -> None:
    init_db()
    cmd = command.strip()[:120]
    if not cmd:
        return
    now = _utc_now()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO command_stats (command, count, last_used) VALUES (?, 1, ?)
            ON CONFLICT(command) DO UPDATE SET count = count + 1, last_used = excluded.last_used
            """,
            (cmd, now),
        )


def top_commands(limit: int = 8) -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT command, count, last_used FROM command_stats ORDER BY count DESC, last_used DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def log_activity(action: str, target: str = "", status: str = "ok", details: str = "") -> None:
    init_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            "INSERT INTO activity_log (action, target, status, details, created_at) VALUES (?, ?, ?, ?, ?)",
            (action, target[:200], status, details[:500], _utc_now()),
        )


def get_activity_log(limit: int = 50) -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT id, action, target, status, details, created_at FROM activity_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Sensitive action confirmation queue
# ---------------------------------------------------------------------------
def create_confirmation(action: str, payload: dict[str, Any], description: str) -> dict[str, Any]:
    init_db()
    token = uuid.uuid4().hex[:16]
    now = _utc_now()
    with _LOCK, _connect() as conn:
        conn.execute(
            "INSERT INTO pending_confirmations (token, action, payload_json, description, created_at) VALUES (?, ?, ?, ?, ?)",
            (token, action, json.dumps(payload), description, now),
        )
    return {
        "token": token,
        "action": action,
        "description": description,
        "created_at": now,
    }


def pop_confirmation(token: str) -> dict[str, Any] | None:
    init_db()
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM pending_confirmations WHERE token = ?", (token,)).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM pending_confirmations WHERE token = ?", (token,))
        return {
            "token": row["token"],
            "action": row["action"],
            "payload": json.loads(row["payload_json"]),
            "description": row["description"],
        }


def list_confirmations() -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT token, action, description, created_at FROM pending_confirmations ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
