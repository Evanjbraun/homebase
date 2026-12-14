from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from homebase import store
from homebase.connectors.base import RawItem
from homebase.connectors.demo import DemoConnector
from homebase.db import open_db
from homebase.sync import sync_connector


def _item(title: str) -> RawItem:
    return RawItem(
        source="slack",
        kind="dm",
        external_id="x1",
        title=title,
        received_at=datetime(2026, 12, 7, tzinfo=UTC),
    )


def test_upsert_dedupes_and_detects_edits(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    assert len(store.upsert_items(conn, [_item("hi")])) == 1
    assert store.upsert_items(conn, [_item("hi")]) == []  # unchanged -> not re-flagged
    assert len(store.upsert_items(conn, [_item("hi (edited)")])) == 1
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_body_is_capped() -> None:
    assert len(RawItem("s", "dm", "1", "t", datetime.now(UTC), body="x" * 10_000).body) == 4000


def test_done_items_hidden(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    (iid,) = store.upsert_items(conn, [_item("hi")])
    store.set_item_state(conn, iid, done_at="2026-12-07T00:00:00+00:00")
    assert store.list_items(conn) == []
    assert len(store.list_items(conn, include_done=True)) == 1


def test_demo_sync_records_health(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    out = asyncio.run(sync_connector(conn, DemoConnector()))
    assert out.health.state == "ok" and len(out.changed_ids) >= 10
    (c,) = store.list_connectors(conn)
    assert c["health"] == "ok" and c["last_sync_at"]
    kinds = {i["kind"] for i in store.list_items(conn)}
    assert {"dm", "announcement", "meeting", "pr_review", "pr_ci"} <= kinds


class _Broken:
    id = "broken"
    kinds = {"dm"}

    async def health(self):  # type: ignore[no-untyped-def]
        from homebase.connectors.base import ConnectorHealth

        return ConnectorHealth("ok")

    async def fetch(self, since, cursor):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")


def test_fetch_errors_are_surfaced_not_swallowed(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    out = asyncio.run(sync_connector(conn, _Broken()))
    assert out.health.state == "error" and "boom" in (out.health.message or "")
    assert store.list_connectors(conn)[0]["health"] == "error"
