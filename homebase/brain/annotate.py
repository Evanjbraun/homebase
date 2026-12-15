"""Store a judgment of an item (from a model or a rule) and its suggested tasks."""

from __future__ import annotations

import sqlite3
from typing import Protocol

from .. import tasks
from .schemas import ActionItem

MIN_TASK_CONFIDENCE = 0.5


class Judgment(Protocol):
    @property
    def priority(self) -> str: ...
    @property
    def needs_reply(self) -> bool: ...
    @property
    def category(self) -> str: ...
    @property
    def summary(self) -> str: ...
    @property
    def reason(self) -> str: ...
    @property
    def action(self) -> str | None: ...


def write_annotation(
    conn: sqlite3.Connection,
    item_id: int,
    item_hash: str,
    j: Judgment,
    *,
    provider: str,
    model: str | None,
    now: str,
) -> None:
    """Store the AI's judgment of an item; item_hash marks which content it judged."""
    conn.execute(
        "INSERT INTO annotations (item_id, item_hash, priority, needs_reply, category,"
        " summary, reason, action, provider, model, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(item_id) DO UPDATE SET item_hash=excluded.item_hash,"
        " priority=excluded.priority, needs_reply=excluded.needs_reply,"
        " category=excluded.category, summary=excluded.summary, reason=excluded.reason,"
        " action=excluded.action, provider=excluded.provider, model=excluded.model,"
        " created_at=excluded.created_at",
        (
            item_id,
            item_hash,
            j.priority,
            int(j.needs_reply),
            j.category,
            j.summary[:140],
            j.reason[:100],
            None if j.action in (None, "none") else j.action,
            provider,
            model,
            now,
        ),
    )


def suggest_tasks(conn: sqlite3.Connection, item_id: int, actions: list[ActionItem]) -> list[int]:
    """Suggested tasks for confident action items (deduped by title + thread)."""
    out = []
    for ai in actions:
        if ai.confidence < MIN_TASK_CONFIDENCE:
            continue
        tid = tasks.suggest(
            conn, ai.title, item_id=item_id, due=ai.due.isoformat() if ai.due else None
        )
        if tid is not None:
            out.append(tid)
    return out
