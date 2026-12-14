"""Write every provider run's usage to usage_events (spec section 11).

Analytics stores counts, models, and timing only, never prompt or message content.
Cost: the CLI-reported figure when present; pricing.toml computation arrives in M7.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from ..brain.providers.base import Usage
from ..db import utcnow
from .pricing import Pricing


def record_usage(
    conn: sqlite3.Connection,
    usage: Usage,
    *,
    origin: str,
    feature: str,
    provider: str,
    model: str | None,
    job_run_id: int | None = None,
    agent_session_id: str | None = None,
    project_path: str | None = None,
    dedupe_key: str | None = None,
    at: str | None = None,
    pricing: Pricing | None = None,
) -> int | None:
    """Insert one usage event. Returns its id, or None if dedupe_key was already seen.

    Prefers a cost the provider reported; otherwise computes one from pricing.toml.
    """
    if usage.cost_usd is None and pricing is not None:
        cost = pricing.cost(
            model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
        )
        if cost is not None:
            usage.cost_usd, usage.cost_source = cost, "computed"
    cur = conn.execute(
        "INSERT OR IGNORE INTO usage_events (at, origin, job_run_id, agent_session_id, feature,"
        " provider, model, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,"
        " reasoning_tokens, total_tokens, cost_usd, cost_source, estimated, duration_ms,"
        " project_path, dedupe_key) VALUES (" + ", ".join("?" * 19) + ")",
        (
            at or utcnow(),
            origin,
            job_run_id,
            agent_session_id,
            feature,
            provider,
            model,
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_write_tokens,
            usage.cache_read_tokens,
            usage.reasoning_tokens,
            usage.total_tokens,
            usage.cost_usd,
            usage.cost_source,
            int(usage.estimated),
            usage.duration_ms,
            project_path,
            dedupe_key or f"hb:{uuid.uuid4()}",
        ),
    )
    return cur.lastrowid if cur.rowcount else None


def usage_today(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT COUNT(*) AS runs, COALESCE(SUM(total_tokens), 0) AS tokens,"
        " SUM(cost_usd) AS cost, COALESCE(SUM(CASE WHEN estimated THEN total_tokens END), 0)"
        " AS estimated_tokens FROM usage_events WHERE at >= date('now')"
    ).fetchone()
    return dict(row)
