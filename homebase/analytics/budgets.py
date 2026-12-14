"""Token and $ budgets with 50/80/100% alerts (spec section 11).

Scopes: global | provider:<id> | origin:homebase | origin:agents | feature:<name>.
Periods: day | week (Monday start) | month, in the user's time zone.
At 100%, Homebase's own jobs in scope are skipped when on_exceed = "pause" (default).
Agent sessions are reported, never throttled: Homebase doesn't control CLIs it didn't
start, so their usage counts toward a budget but nothing ever stops them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from ..db import utcnow
from .rollup import tzinfo

THRESHOLDS = (50, 80, 100)
ORIGIN_ALIASES = {"agents": "agent_session", "homebase": "homebase"}


@dataclass(frozen=True)
class Budget:
    scope: str
    period: str
    tokens: int | None = None
    usd: float | None = None
    on_exceed: str = "pause"

    @property
    def label(self) -> str:
        return f"{self.scope} / {self.period}"


def parse_budgets(raw: list[dict[str, Any]] | None) -> tuple[list[Budget], list[str]]:
    budgets, errors = [], []
    for i, b in enumerate(raw or []):
        scope, period = str(b.get("scope", "global")), str(b.get("period", "day"))
        ok_scope = scope == "global" or scope.split(":", 1)[0] in ("provider", "origin", "feature")
        if not ok_scope or period not in ("day", "week", "month"):
            errors.append(f"budget #{i + 1}: bad scope/period {scope!r}/{period!r}")
            continue
        if scope.startswith("origin:") and scope.split(":", 1)[1] not in ORIGIN_ALIASES:
            errors.append(f"budget #{i + 1}: origin must be homebase or agents")
            continue
        tokens, usd = b.get("tokens"), b.get("usd")
        if tokens is None and usd is None:
            errors.append(f"budget #{i + 1}: needs tokens and/or usd")
            continue
        on_exceed = str(b.get("on_exceed", "pause"))
        budgets.append(
            Budget(
                scope,
                period,
                int(tokens) if tokens is not None else None,
                float(usd) if usd is not None else None,
                on_exceed if on_exceed in ("pause", "warn") else "pause",
            )
        )
    return budgets, errors


def window(period: str, now: datetime, tz: str) -> tuple[str, str, str]:
    """(start_utc, end_utc, key) of the period containing `now`."""
    z = tzinfo(tz)
    local = now.astimezone(z) if z else now.astimezone()
    day = local.date()
    if period == "day":
        start_d, end_d = day, day + timedelta(days=1)
    elif period == "week":
        start_d = day - timedelta(days=day.weekday())
        end_d = start_d + timedelta(days=7)
    else:
        start_d = day.replace(day=1)
        end_d = (start_d + timedelta(days=32)).replace(day=1)
    tzi = local.tzinfo
    start = datetime.combine(start_d, time.min, tzinfo=tzi)
    end = datetime.combine(end_d, time.min, tzinfo=tzi)
    return (
        start.astimezone(UTC).isoformat(timespec="seconds"),
        end.astimezone(UTC).isoformat(timespec="seconds"),
        f"{period}:{start_d.isoformat()}",
    )


def _scope_sql(scope: str) -> tuple[str, list[Any]]:
    if scope == "global":
        return "", []
    kind, value = scope.split(":", 1)
    if kind == "origin":
        return " AND origin = ?", [ORIGIN_ALIASES[value]]
    return f" AND {kind} = ?", [value]


def used(conn: sqlite3.Connection, b: Budget, start: str, end: str) -> tuple[int, float]:
    where, params = _scope_sql(b.scope)
    row = conn.execute(
        "SELECT COALESCE(SUM(total_tokens), 0), COALESCE(SUM(cost_usd), 0) FROM usage_events"
        f" WHERE at >= ? AND at < ?{where}",
        (start, end, *params),
    ).fetchone()
    return int(row[0]), float(row[1])


def status(conn: sqlite3.Connection, b: Budget, now: datetime, tz: str) -> dict[str, Any]:
    start, end, key = window(b.period, now, tz)
    tok, usd = used(conn, b, start, end)
    pcts = []
    if b.tokens:
        pcts.append(100 * tok / b.tokens)
    if b.usd:
        pcts.append(100 * usd / b.usd)
    pct = max(pcts) if pcts else 0.0
    return {
        "scope": b.scope,
        "period": b.period,
        "period_key": key,
        "tokens_used": tok,
        "tokens_limit": b.tokens,
        "usd_used": round(usd, 4),
        "usd_limit": b.usd,
        "pct": round(pct, 1),
        "on_exceed": b.on_exceed,
        "exceeded": pct >= 100,
    }


def evaluate(
    conn: sqlite3.Connection, budgets: list[Budget], now: datetime, tz: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Current status of every budget, plus thresholds crossed for the first time."""
    statuses, alerts = [], []
    for b in budgets:
        st = status(conn, b, now, tz)
        statuses.append(st)
        for th in THRESHOLDS:
            if st["pct"] < th:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO budget_alerts (at, scope, period, period_key,"
                " threshold_pct, used, limit_value) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    utcnow(),
                    b.scope,
                    b.period,
                    st["period_key"],
                    th,
                    st["tokens_used"] if b.tokens else st["usd_used"],
                    b.tokens if b.tokens else b.usd,
                ),
            )
            if cur.rowcount:
                alerts.append({**st, "threshold": th})
    return statuses, alerts


def blocking_budget(
    conn: sqlite3.Connection,
    budgets: list[Budget],
    *,
    provider: str,
    feature: str,
    now: datetime,
    tz: str,
) -> dict[str, Any] | None:
    """A paused, exhausted budget that covers this Homebase job, if any."""
    applies = {"global", f"provider:{provider}", "origin:homebase", f"feature:{feature}"}
    for b in budgets:
        if b.on_exceed == "pause" and b.scope in applies:
            st = status(conn, b, now, tz)
            if st["exceeded"]:
                return st
    return None
