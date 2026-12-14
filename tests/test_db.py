from __future__ import annotations

from pathlib import Path

from homebase.db import connect, migrate, open_db


def test_migrations_apply_once(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.db")
    files = sorted(
        p.name
        for p in (Path(__file__).parent.parent / "homebase" / "migrations").glob(
            "[0-9][0-9][0-9]_*.sql"
        )
    )
    assert files[0] == "001_init.sql" and migrate(conn) == files
    assert migrate(conn) == []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in [
        "items",
        "item_state",
        "annotations",
        "tasks",
        "jobs",
        "job_runs",
        "usage_events",
        "usage_daily",
        "transcript_offsets",
        "budget_alerts",
        "agent_sessions",
        "audit",
    ]:
        assert t in tables


def test_wal_mode(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
