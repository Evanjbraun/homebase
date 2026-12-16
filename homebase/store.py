"""Data access for items, item state, and connector health."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from .connectors.base import ConnectorHealth, RawItem
from .db import utcnow
from .handoff import item_action

ITEM_COLUMNS = """
  i.id, i.source, i.kind, i.external_id, i.thread_id, i.author, i.title, i.body, i.url,
  i.received_at, i.updated_at, i.raw,
  s.done_at, s.snoozed_until, s.pinned, s.read_at, s.resolved_at, s.action_dismissed_at,
  a.priority, a.summary, a.needs_reply, a.action, a.category
"""


def upsert_items(conn: sqlite3.Connection, items: list[RawItem]) -> list[int]:
    """Insert new items and update changed ones. Returns ids of new or changed items."""
    changed: list[int] = []
    now = utcnow()
    for it in items:
        h = it.content_hash
        row = conn.execute(
            "SELECT id, content_hash, raw FROM items WHERE source = ? AND external_id = ?",
            (it.source, it.external_id),
        ).fetchone()
        fields = (
            it.kind,
            it.thread_id,
            it.author,
            it.title,
            it.body,
            it.url,
            it.received_at.astimezone(UTC).isoformat(timespec="seconds"),
            h,
            json.dumps(it.raw),
        )
        if row is None:
            cur = conn.execute(
                "INSERT INTO items (kind, thread_id, author, title, body, url, received_at,"
                " content_hash, raw, source, external_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*fields, it.source, it.external_id, now, now),
            )
            assert cur.lastrowid is not None
            changed.append(cur.lastrowid)
        elif row["content_hash"] != h or row["raw"] != json.dumps(it.raw):
            conn.execute(
                "UPDATE items SET kind=?, thread_id=?, author=?, title=?, body=?, url=?,"
                " received_at=?, content_hash=?, raw=?, updated_at=? WHERE id=?",
                (*fields, now, row["id"]),
            )
            changed.append(row["id"])
    return changed


def _item_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    metadata = json.loads(d.pop("raw") or "{}")
    if d["kind"] == "email":
        d["email"] = metadata.get("email", {})
    d["pinned"] = bool(d["pinned"])
    d["needs_reply"] = None if d["needs_reply"] is None else bool(d["needs_reply"])
    d["action"] = item_action(d["action"], d["url"], metadata)  # a suggested next step
    return d


def list_items(
    conn: sqlite3.Connection,
    *,
    ids: list[int] | None = None,
    include_done: bool = False,
    limit: int = 500,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if ids is not None:
        if not ids:
            return []
        where.append(f"i.id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if not include_done:
        where.append("s.done_at IS NULL AND s.resolved_at IS NULL")
    sql = (
        f"SELECT {ITEM_COLUMNS} FROM items i"
        " LEFT JOIN item_state s ON s.item_id = i.id"
        " LEFT JOIN annotations a ON a.item_id = i.id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY i.received_at DESC LIMIT ?"
    )
    params.append(limit)
    return [_item_dict(r) for r in conn.execute(sql, params)]


def get_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    rows = list_items(conn, ids=[item_id], include_done=True)
    return rows[0] if rows else None


def set_item_state(conn: sqlite3.Connection, item_id: int, **fields: Any) -> None:
    allowed = {
        "done_at",
        "snoozed_until",
        "pinned",
        "read_at",
        "resolved_at",
        "action_dismissed_at",
    }
    assert set(fields) <= allowed, fields
    conn.execute("INSERT OR IGNORE INTO item_state (item_id) VALUES (?)", (item_id,))
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE item_state SET {sets} WHERE item_id = ?", (*fields.values(), item_id))


def ensure_connector(conn: sqlite3.Connection, connector_id: str, *, enabled: bool = True) -> None:
    """Register a connector. `enabled` only applies the first time; the user owns it after."""
    conn.execute(
        "INSERT OR IGNORE INTO connectors (id, enabled) VALUES (?, ?)", (connector_id, int(enabled))
    )


def set_connector_enabled(conn: sqlite3.Connection, connector_id: str, enabled: bool) -> None:
    """Turn a connector (or collector source) on or off, registering it if it's new."""
    conn.execute(
        "INSERT INTO connectors (id, enabled) VALUES (?, ?)"
        " ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled",
        (connector_id, int(enabled)),
    )


def connector_enabled(conn: sqlite3.Connection, connector_id: str) -> bool:
    row = conn.execute("SELECT enabled FROM connectors WHERE id = ?", (connector_id,)).fetchone()
    return bool(row and row["enabled"])


def record_health(
    conn: sqlite3.Connection, connector_id: str, health: ConnectorHealth, *, synced: bool
) -> None:
    ensure_connector(conn, connector_id)
    if synced:
        conn.execute(
            "UPDATE connectors SET health=?, health_msg=?, last_sync_at=? WHERE id=?",
            (health.state, health.message, utcnow(), connector_id),
        )
    else:
        conn.execute(
            "UPDATE connectors SET health=?, health_msg=? WHERE id=?",
            (health.state, health.message, connector_id),
        )


THIN_READ = 1  # a message source's first read finding this many or fewer is suspicious


def thin_read(window: str | None, first_found: int | None, last_found: int | None) -> bool:
    """Its first and latest reads found almost nothing, so it may read too little. Only
    message sources ("new" window) count: a quiet calendar day is normal."""
    return (
        window == "new"
        and first_found is not None
        and first_found <= THIN_READ
        and (last_found or 0) <= THIN_READ
    )


def list_connectors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, enabled, health, health_msg, last_sync_at, config, first_found, last_found"
        " FROM connectors ORDER BY id"
    )
    out = []
    for r in rows:
        d = {**dict(r), "enabled": bool(r["enabled"])}
        cfg = json.loads(d.pop("config") or "{}")
        if cfg.get("collector"):  # a source the agent collector reads (agent:<name>)
            d["collector"] = {k: cfg.get(k) for k in ("kinds", "window", "tools", "servers")}
            d["thin"] = thin_read(cfg.get("window"), d["first_found"], d["last_found"])
        out.append(d)
    return out


def is_snoozed(item: dict[str, Any], now: datetime | None = None) -> bool:
    until = item.get("snoozed_until")
    if not until:
        return False
    return datetime.fromisoformat(until) > (now or datetime.now(UTC))


def reconcile(
    conn: sqlite3.Connection, source: str, kinds: set[str], present: set[str]
) -> list[int]:
    """Resolve items of `kinds` missing from a complete fetch; revive ones that came back.

    Returns ids whose visibility changed.
    """
    if not kinds:
        return []
    marks = ",".join("?" * len(kinds))
    rows = conn.execute(
        f"SELECT i.id, i.external_id, s.resolved_at FROM items i"
        f" LEFT JOIN item_state s ON s.item_id = i.id"
        f" WHERE i.source = ? AND i.kind IN ({marks})",
        (source, *kinds),
    ).fetchall()
    changed = []
    now = utcnow()
    for r in rows:
        gone = r["external_id"] not in present
        if gone and r["resolved_at"] is None:
            set_item_state(conn, r["id"], resolved_at=now)
            changed.append(r["id"])
        elif not gone and r["resolved_at"] is not None:
            set_item_state(conn, r["id"], resolved_at=None)
            changed.append(r["id"])
    return changed
