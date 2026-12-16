"""Digest: a 5-8 bullet Brief of what matters now, linked to item ids."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..db import utcnow
from .context import BrainContext, load_prompt
from .runner import run_structured
from .schemas import DIGEST_SCHEMA, DigestResult

MAX_ITEMS = 40
_PRIORITY_RANK = {"p0": 0, "p1": 1, "p2": 2, "p3": 3, None: 2}


@dataclass
class DigestOutcome:
    items_in: int
    digest_id: int | None


def select_items(ctx: BrainContext) -> list[dict[str, Any]]:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    rows = ctx.conn.execute(
        "SELECT i.id, i.source, i.kind, i.author, i.title, i.body, i.received_at,"
        " a.priority, a.summary, a.needs_reply, a.category FROM items i"
        " LEFT JOIN annotations a ON a.item_id = i.id"
        " LEFT JOIN item_state s ON s.item_id = i.id"
        " WHERE s.done_at IS NULL AND s.resolved_at IS NULL"
        " AND (s.snoozed_until IS NULL OR s.snoozed_until <= ?)"
        " AND i.received_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-2 days')"
        " ORDER BY i.received_at DESC",
        (now,),
    ).fetchall()
    items = [dict(r) for r in rows if ctx.ai_allowed(r["source"])]
    items.sort(key=lambda r: _PRIORITY_RANK.get(r["priority"], 2))
    return items[:MAX_ITEMS]


async def run_digest(ctx: BrainContext) -> DigestOutcome:
    items = select_items(ctx)
    if not items:
        return DigestOutcome(0, None)  # nothing to summarize: no model call
    now = datetime.now(UTC)
    prompt = (
        f"PROFILE (written by the user):\n{ctx.profile}\n\n"
        f"Now: {now.isoformat(timespec='minutes')}\n\n"
        f"ITEMS ({len(items)}, most important first):\n"
        + ctx.render_items(items, extra=("priority", "summary", "needs_reply", "category"))
    )
    result = await run_structured(
        ctx.provider,
        system=load_prompt("digest"),
        prompt=prompt,
        schema=DIGEST_SCHEMA,
        model_cls=DigestResult,
        model=ctx.model,
        effort=ctx.effort,
        timeout_s=ctx.timeout_s,
        on_usage=ctx.record,
    )
    known = {it["id"] for it in items}
    bullets = [
        {"text": b.text, "item_ids": [i for i in b.item_ids if i in known]} for b in result.bullets
    ]
    return DigestOutcome(len(items), save_digest(ctx.conn, bullets))


def save_digest(conn: sqlite3.Connection, bullets: list[dict[str, Any]]) -> int:
    ids = sorted({i for b in bullets for i in b["item_ids"]})
    body = "\n".join(f"- {b['text']}" for b in bullets)
    cur = conn.execute(
        "INSERT INTO digests (created_at, body_md, item_ids, bullets) VALUES (?, ?, ?, ?)",
        (utcnow(), body, json.dumps(ids), json.dumps(bullets)),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def latest_digest(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, created_at, bullets FROM digests ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "bullets": json.loads(row["bullets"] or "[]"),
    }
