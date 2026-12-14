"""Run a connector fetch, persist items, record honest health. No AI here."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import store
from .connectors.base import Connector, ConnectorError, ConnectorHealth


@dataclass
class SyncOutcome:
    connector_id: str
    health: ConnectorHealth
    changed_ids: list[int]


async def sync_connector(conn: sqlite3.Connection, connector: Connector) -> SyncOutcome:
    health = await connector.health()
    if health.state != "ok":
        store.record_health(conn, connector.id, health, synced=False)
        return SyncOutcome(connector.id, health, [])
    cursor_row = conn.execute(
        "SELECT cursor FROM connectors WHERE id = ?", (connector.id,)
    ).fetchone()
    try:
        result = await connector.fetch(None, cursor_row["cursor"] if cursor_row else None)
    except ConnectorError as exc:  # needs_auth, rate_limited, forbidden, ...
        store.record_health(conn, connector.id, exc.health, synced=False)
        return SyncOutcome(connector.id, exc.health, [])
    except Exception as exc:  # surfaced in the UI, never swallowed
        health = ConnectorHealth("error", f"{type(exc).__name__}: {exc}")
        store.record_health(conn, connector.id, health, synced=False)
        return SyncOutcome(connector.id, health, [])
    conn.execute("BEGIN")
    try:
        changed = store.upsert_items(conn, result.items)
        # A connector may emit several product sources (msgraph -> outlook, teams).
        for source in getattr(connector, "sources", None) or {connector.id}:
            present = {i.external_id for i in result.items if i.source == source}
            for item_id in store.reconcile(conn, source, result.complete_kinds, present):
                if item_id not in changed:
                    changed.append(item_id)
        store.record_health(conn, connector.id, health, synced=True)
        conn.execute("UPDATE connectors SET cursor = ? WHERE id = ?", (result.cursor, connector.id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return SyncOutcome(connector.id, health, changed)
