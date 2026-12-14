"""Tasks: AI-suggested (accept/dismiss) and user-created."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .db import utcnow

TRANSITIONS = {
    "accept": ({"suggested"}, "open"),
    "dismiss": ({"suggested", "open"}, "dismissed"),
    "done": ({"suggested", "open"}, "done"),
    "reopen": ({"done", "dismissed"}, "open"),
}


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def _thread_of(conn: sqlite3.Connection, item_id: int | None) -> str | None:
    if item_id is None:
        return None
    row = conn.execute("SELECT thread_id, id FROM items WHERE id = ?", (item_id,)).fetchone()
    return (row["thread_id"] or f"item:{row['id']}") if row else None


def suggest(
    conn: sqlite3.Connection, title: str, *, item_id: int | None, due: str | None
) -> int | None:
    """Create a suggested AI task unless one with the same normalized title + thread exists
    (in any status: a dismissed suggestion must not come back)."""
    norm, thread = normalize_title(title), _thread_of(conn, item_id)
    for row in conn.execute("SELECT t.title, t.item_id FROM tasks t WHERE t.origin = 'ai'"):
        if normalize_title(row["title"]) == norm and _thread_of(conn, row["item_id"]) == thread:
            return None
    now = utcnow()
    cur = conn.execute(
        "INSERT INTO tasks (title, status, due, item_id, origin, created_at, updated_at)"
        " VALUES (?, 'suggested', ?, ?, 'ai', ?, ?)",
        (title.strip()[:200], due, item_id, now, now),
    )
    return cur.lastrowid


def create(
    conn: sqlite3.Connection, title: str, *, item_id: int | None = None, due: str | None = None
) -> int:
    now = utcnow()
    cur = conn.execute(
        "INSERT INTO tasks (title, status, due, item_id, origin, created_at, updated_at)"
        " VALUES (?, 'open', ?, ?, 'user', ?, ?)",
        (title.strip()[:200], due, item_id, now, now),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def transition(conn: sqlite3.Connection, task_id: int, action: str) -> dict[str, Any]:
    if action not in TRANSITIONS:
        raise ValueError(f"unknown action {action}")
    allowed_from, to = TRANSITIONS[action]
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    if row["status"] not in allowed_from:
        raise ValueError(f"can't {action} a {row['status']} task")
    conn.execute(
        "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?", (to, utcnow(), task_id)
    )
    task = get(conn, task_id)
    assert task is not None
    return task


_SELECT = (
    "SELECT t.id, t.title, t.status, t.due, t.item_id, t.origin, t.created_at, t.updated_at,"
    " i.source AS item_source, i.url AS item_url, i.author AS item_author"
    " FROM tasks t LEFT JOIN items i ON i.id = t.item_id"
)


def get(conn: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
    row = conn.execute(_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def list_tasks(conn: sqlite3.Connection, *, ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Suggested and open tasks, plus anything closed in the last 7 days."""
    if ids is not None:
        if not ids:
            return []
        q = _SELECT + f" WHERE t.id IN ({','.join('?' * len(ids))})"
        return [dict(r) for r in conn.execute(q, ids)]
    q = (
        _SELECT + " WHERE t.status IN ('suggested', 'open')"
        " OR t.updated_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-7 days')"
        " ORDER BY t.created_at DESC LIMIT 500"
    )
    return [dict(r) for r in conn.execute(q)]
