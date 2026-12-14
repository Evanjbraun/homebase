"""Analytics queries: KPIs, daily series, breakdowns, efficiency, top sessions, CSV.

Counts, models, and timing only. Analytics never stores or returns message content.
"""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import PurePath
from typing import Any

from .rollup import day_bounds_utc, local_date

STACKS = {"provider", "origin", "feature", "model"}
FILTERS = ("provider", "model", "origin", "feature")


def _where(filters: dict[str, str | None]) -> tuple[str, list[Any]]:
    parts, params = [], []
    for k in FILTERS:
        v = filters.get(k)
        if v:
            parts.append(f"{k} = ?")
            params.append(v)
    return (" AND " + " AND ".join(parts) if parts else ""), params


def _sum(
    conn: sqlite3.Connection, start: str, end: str, where: str, params: list[Any]
) -> dict[str, Any]:
    r = conn.execute(
        "SELECT COUNT(*) runs, COALESCE(SUM(total_tokens),0) tokens,"
        " COALESCE(SUM(input_tokens),0) input, COALESCE(SUM(cache_read_tokens),0) cache_read,"
        " COALESCE(SUM(cost_usd),0) cost,"
        " COALESCE(SUM(CASE WHEN estimated THEN total_tokens ELSE 0 END),0) est,"
        " COALESCE(SUM(CASE WHEN cost_source='none' THEN total_tokens ELSE 0 END),0) unpriced"
        f" FROM usage_events WHERE at >= ? AND at < ?{where}",
        (start, end, *params),
    ).fetchone()
    d = dict(r)
    denom = d["input"] + d["cache_read"]
    d["cache_hit_rate"] = round(d["cache_read"] / denom, 4) if denom else None
    d["avg_tokens_per_run"] = round(d["tokens"] / d["runs"]) if d["runs"] else None
    d["pct_estimated"] = round(100 * d["est"] / d["tokens"], 1) if d["tokens"] else 0.0
    d["pct_unpriced"] = round(100 * d["unpriced"] / d["tokens"], 1) if d["tokens"] else 0.0
    d["cost"] = round(d["cost"], 4)
    return d


def _days(start_day: str, end_day: str) -> list[str]:
    a, b = date.fromisoformat(start_day), date.fromisoformat(end_day)
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def _breakdown(
    conn: sqlite3.Connection,
    col: str,
    start: str,
    end: str,
    where: str,
    params: list[Any],
    limit: int = 50,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT COALESCE({col}, '') AS key, COUNT(*) runs, SUM(total_tokens) tokens,"
        " COALESCE(SUM(cost_usd), 0) cost, SUM(CASE WHEN estimated THEN 1 ELSE 0 END) est_runs"
        f" FROM usage_events WHERE at >= ? AND at < ?{where} GROUP BY key"
        " ORDER BY tokens DESC LIMIT ?",
        (start, end, *params, limit),
    ).fetchall()
    return [{**dict(r), "cost": round(r["cost"], 4)} for r in rows]


def report(
    conn: sqlite3.Connection,
    *,
    start_day: str,
    end_day: str,
    tz: str,
    filters: dict[str, str | None],
    stack: str = "provider",
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    stack = stack if stack in STACKS else "provider"
    where, params = _where(filters)
    start, _ = day_bounds_utc(start_day, tz)
    _, end = day_bounds_utc(end_day, tz)
    today = local_date(now.isoformat(), tz)

    def last_n(n: int) -> dict[str, Any]:
        s, _ = day_bounds_utc((date.fromisoformat(today) - timedelta(days=n - 1)).isoformat(), tz)
        _, e = day_bounds_utc(today, tz)
        return _sum(conn, s, e, where, params)

    # Daily series from rollups (kept forever), stacked by the chosen dimension.
    series_rows = conn.execute(  # usage_daily has the same filter columns as usage_events
        f"SELECT date, {stack} AS k, SUM(total_tokens) tokens, SUM(cost_usd) cost"
        f" FROM usage_daily WHERE date >= ? AND date <= ?{where} GROUP BY date, k",
        (start_day, end_day, *params),
    ).fetchall()
    keys = sorted({r["k"] or "(none)" for r in series_rows})
    daily: dict[str, dict[str, Any]] = {
        d: {"date": d, "total": 0, "cost": 0.0, "by": dict.fromkeys(keys, 0)}
        for d in _days(start_day, end_day)
    }
    for r in series_rows:
        if r["date"] in daily:
            row = daily[r["date"]]
            row["by"][r["k"] or "(none)"] += r["tokens"]
            row["total"] += r["tokens"]
            row["cost"] = round(row["cost"] + (r["cost"] or 0), 4)

    # Projects: agent sessions grouped by folder name.
    projects: dict[str, dict[str, Any]] = {}
    for r in _breakdown(conn, "project_path", start, end, where, params, limit=500):
        name = PurePath(r["key"].replace("\\", "/")).name if r["key"] else "(Homebase jobs)"
        p = projects.setdefault(name, {"key": name, "runs": 0, "tokens": 0, "cost": 0.0})
        p["runs"] += r["runs"]
        p["tokens"] += r["tokens"]
        p["cost"] = round(p["cost"] + r["cost"], 4)

    sessions = conn.execute(
        "SELECT agent_session_id AS session, provider, MAX(model) model,"
        " MAX(project_path) project_path, MIN(at) first_at, MAX(at) last_at, COUNT(*) runs,"
        " SUM(total_tokens) tokens, COALESCE(SUM(cost_usd), 0) cost FROM usage_events"
        f" WHERE origin = 'agent_session' AND at >= ? AND at < ?{where}"
        " GROUP BY agent_session_id, provider ORDER BY tokens DESC LIMIT 10",
        (start, end, *params),
    ).fetchall()

    return {
        "range": {"start": start_day, "end": end_day, "tz": tz or "local"},
        "filters": {k: filters.get(k) for k in FILTERS},
        "stack": stack,
        "kpis": {
            "today": last_n(1),
            "d7": last_n(7),
            "d30": last_n(30),
            "range": _sum(conn, start, end, where, params),
        },
        "daily": list(daily.values()),
        "stack_keys": keys,
        "by_provider": _breakdown(conn, "provider", start, end, where, params),
        "by_model": _breakdown(conn, "model", start, end, where, params),
        "by_feature": _breakdown(conn, "feature", start, end, where, params),
        "by_project": sorted(projects.values(), key=lambda p: -p["tokens"]),
        "top_sessions": [
            {
                **dict(r),
                "cost": round(r["cost"], 4),
                "project": PurePath((r["project_path"] or "").replace("\\", "/")).name or None,
            }
            for r in sessions
        ],
        "efficiency": efficiency(conn, start, end),
        "options": {
            k: [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT {k} FROM usage_daily WHERE {k} != '' ORDER BY 1"
                )
            ]
            for k in FILTERS
        },
    }


def efficiency(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    def tokens_for(feature: str) -> int:
        return int(
            conn.execute(
                "SELECT COALESCE(SUM(total_tokens),0) FROM usage_events WHERE origin='homebase'"
                " AND feature=? AND at >= ? AND at < ?",
                (feature, start, end),
            ).fetchone()[0]
        )

    triage_items = conn.execute(
        "SELECT COALESCE(SUM(items_out),0), COALESCE(AVG(items_in),0), COUNT(*) FROM job_runs"
        " WHERE job_id='triage' AND status='ok' AND items_in > 0 AND started_at >= ?"
        " AND started_at < ?",
        (start, end),
    ).fetchone()
    digests = conn.execute(
        "SELECT COUNT(*) FROM job_runs WHERE job_id='digest' AND status='ok' AND items_out > 0"
        " AND started_at >= ? AND started_at < ?",
        (start, end),
    ).fetchone()[0]
    accepted = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE origin='ai' AND status IN ('open','done')"
        " AND created_at >= ? AND created_at < ?",
        (start, end),
    ).fetchone()[0]
    homebase_tokens = int(
        conn.execute(
            "SELECT COALESCE(SUM(total_tokens),0) FROM usage_events WHERE origin='homebase'"
            " AND at >= ? AND at < ?",
            (start, end),
        ).fetchone()[0]
    )
    t_tokens, d_tokens = tokens_for("triage"), tokens_for("digest")
    return {
        "tokens_per_triaged_item": round(t_tokens / triage_items[0]) if triage_items[0] else None,
        "tokens_per_digest": round(d_tokens / digests) if digests else None,
        "tokens_per_accepted_task": round(homebase_tokens / accepted) if accepted else None,
        "avg_triage_batch": round(triage_items[1], 1) if triage_items[2] else None,
        "accepted_tasks": accepted,
    }


def batch_fill_rate(avg_batch: float | None, batch_size: int) -> float | None:
    return round(100 * avg_batch / batch_size, 1) if avg_batch and batch_size else None


def events_csv(
    conn: sqlite3.Connection,
    *,
    start_day: str,
    end_day: str,
    tz: str,
    filters: dict[str, str | None],
) -> str:
    where, params = _where(filters)
    start, _ = day_bounds_utc(start_day, tz)
    _, end = day_bounds_utc(end_day, tz)
    cols = [
        "at",
        "origin",
        "feature",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_write_tokens",
        "cache_read_tokens",
        "reasoning_tokens",
        "total_tokens",
        "cost_usd",
        "cost_source",
        "estimated",
        "duration_ms",
        "project_path",
        "agent_session_id",
        "job_run_id",
    ]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in conn.execute(
        f"SELECT {', '.join(cols)} FROM usage_events WHERE at >= ? AND at < ?{where} ORDER BY at",
        (start, end, *params),
    ):
        w.writerow(list(r))
    return buf.getvalue()


def spend_summary(
    conn: sqlite3.Connection, *, tz: str, now: datetime, budgets: list[dict[str, Any]]
) -> dict[str, Any]:
    today = local_date(now.isoformat(), tz)
    start, end = day_bounds_utc(today, tz)
    t = _sum(conn, start, end, "", [])
    first = (date.fromisoformat(today) - timedelta(days=13)).isoformat()
    rows = {
        r[0]: (r[1], r[2])
        for r in conn.execute(
            "SELECT date, SUM(total_tokens), SUM(cost_usd) FROM usage_daily WHERE date >= ?"
            " AND date <= ? GROUP BY date",
            (first, today),
        )
    }
    series = [
        {
            "date": d,
            "tokens": rows.get(d, (0, 0))[0] or 0,
            "cost": round(rows.get(d, (0, 0))[1] or 0, 4),
        }
        for d in _days(first, today)
    ]
    top = conn.execute(
        "SELECT CASE WHEN origin='homebase' THEN 'Homebase ' || feature"
        " ELSE provider || ' · ' || COALESCE(project_path, agent_session_id, '?') END label,"
        " SUM(total_tokens) tokens FROM usage_events WHERE at >= ? AND at < ?"
        " GROUP BY label ORDER BY tokens DESC LIMIT 1",
        (start, end),
    ).fetchone()
    label = None
    if top:
        label = top["label"]
        if " · " in label:  # show the folder name, not the full path
            head, _, path = label.partition(" · ")
            label = f"{head} · {PurePath(path.replace(chr(92), '/')).name}"
    day_budgets = [b for b in budgets if b["period"] == "day"]
    budget = next(
        (b for b in day_budgets if b["scope"] == "global"),
        day_budgets[0] if day_budgets else (budgets[0] if budgets else None),
    )
    return {
        "today": today,
        "tokens": t["tokens"],
        "cost": t["cost"],
        "runs": t["runs"],
        "pct_estimated": t["pct_estimated"],
        "pct_unpriced": t["pct_unpriced"],
        "series": series,
        "top": {"label": label, "tokens": top["tokens"]} if top else None,
        "budget": budget,
    }
