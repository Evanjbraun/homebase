"""usage_daily rollups, keyed by the user's local date.

Rebuilt per affected day from usage_events (a GROUP BY over one day is cheap), which
keeps rollups exact even when an event's totals are corrected. usage_daily is kept
forever; usage_events are pruned after 90 days by retention.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def tzinfo(tz: str) -> ZoneInfo | None:
    if not tz:
        return None
    try:
        return ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        return None


def local_date(at_iso: str, tz: str) -> str:
    dt = datetime.fromisoformat(at_iso)
    z = tzinfo(tz)
    return (dt.astimezone(z) if z else dt.astimezone()).date().isoformat()


def day_bounds_utc(day: str, tz: str) -> tuple[str, str]:
    d = date.fromisoformat(day)
    z = tzinfo(tz)
    naive = datetime.combine(d, time.min)
    start = naive.replace(tzinfo=z) if z else naive.astimezone()  # machine zone if unset
    end = start + timedelta(days=1)
    return (
        start.astimezone(UTC).isoformat(timespec="seconds"),
        end.astimezone(UTC).isoformat(timespec="seconds"),
    )


def rebuild_days(conn: sqlite3.Connection, days: Iterable[str], tz: str) -> int:
    n = 0
    for day in sorted(set(days)):
        start, end = day_bounds_utc(day, tz)
        conn.execute("DELETE FROM usage_daily WHERE date = ?", (day,))
        conn.execute(
            "INSERT INTO usage_daily (date, origin, feature, provider, model, project_path, runs,"
            " input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, total_tokens,"
            " cost_usd, estimated_tokens)"
            " SELECT ?, origin, feature, provider, COALESCE(model, ''), COALESCE(project_path, ''),"
            " COUNT(*), SUM(input_tokens), SUM(output_tokens), SUM(cache_write_tokens),"
            " SUM(cache_read_tokens), SUM(total_tokens), COALESCE(SUM(cost_usd), 0),"
            " SUM(CASE WHEN estimated THEN total_tokens ELSE 0 END)"
            " FROM usage_events WHERE at >= ? AND at < ?"
            " GROUP BY origin, feature, provider, COALESCE(model, ''), COALESCE(project_path, '')",
            (day, start, end),
        )
        n += 1
    return n


def rebuild_for_events(conn: sqlite3.Connection, event_times: Iterable[str], tz: str) -> int:
    return rebuild_days(conn, {local_date(t, tz) for t in event_times}, tz)
