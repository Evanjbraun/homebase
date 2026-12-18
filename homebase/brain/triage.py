"""Triage: annotate new/changed items in batches and suggest tasks (spec section 8)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..db import utcnow
from ..hours import local_now
from .annotate import suggest_tasks, write_annotation
from .context import BrainContext, load_prompt
from .rules import RULE_KINDS, apply_rules
from .runner import run_structured
from .schemas import TRIAGE_SCHEMA, TriageResult


@dataclass
class TriageOutcome:
    items_in: int = 0
    annotated_ids: list[int] = field(default_factory=list)
    task_ids: list[int] = field(default_factory=list)
    pending: int = 0  # still untriaged after this batch


def select_pending(ctx: BrainContext, limit: int) -> tuple[list[dict[str, Any]], int]:
    rows = ctx.conn.execute(
        "SELECT i.id, i.source, i.kind, i.author, i.title, i.body, i.received_at, i.content_hash"
        " FROM items i"
        " LEFT JOIN annotations a ON a.item_id = i.id"
        " LEFT JOIN item_state s ON s.item_id = i.id"
        " WHERE (a.item_id IS NULL OR a.item_hash != i.content_hash)"
        " AND s.done_at IS NULL AND s.resolved_at IS NULL"
        f" AND i.kind NOT IN ({','.join('?' * len(RULE_KINDS))})"  # judged by rules, not a model
        " ORDER BY i.received_at DESC",
        sorted(RULE_KINDS),
    ).fetchall()
    allowed = [dict(r) for r in rows if ctx.ai_allowed(r["source"])]
    return allowed[:limit], max(0, len(allowed) - limit)


async def run_triage(ctx: BrainContext) -> TriageOutcome:
    batch_size = max(1, int(ctx.settings.get("triage.batch_size")))
    ruled, rule_tasks = apply_rules(ctx.conn)  # sweep anything sync didn't already judge
    batch, remaining = select_pending(ctx, batch_size)
    out = TriageOutcome(
        items_in=len(batch), annotated_ids=ruled, task_ids=rule_tasks, pending=remaining
    )
    if not batch:
        return out  # nothing that needs judgment: no model call

    # The user's date, not UTC: in a US evening UTC is already tomorrow, and due dates slip.
    today = local_now(ctx.clock(), str(ctx.settings.get("hours.timezone") or "")).date().isoformat()
    prompt = (
        f"PROFILE (written by the user):\n{ctx.profile}\n\nToday is {today}.\n\n"
        f"ITEMS ({len(batch)}):\n{ctx.render_items(batch)}"
    )
    result = await run_structured(
        ctx.provider,
        system=load_prompt("triage"),
        prompt=prompt,
        schema=TRIAGE_SCHEMA,
        model_cls=TriageResult,
        model=ctx.model,
        effort=ctx.effort,
        timeout_s=ctx.timeout_s,
        on_usage=ctx.record,
    )

    by_id = {it["id"]: it for it in batch}
    now = utcnow()
    ctx.conn.execute("BEGIN")
    try:
        for entry in result.items:
            item = by_id.get(entry.item_id)
            if item is None:
                continue  # model invented an id; ignore it
            write_annotation(
                ctx.conn,
                item["id"],
                item["content_hash"],
                entry,
                provider=ctx.provider.id,
                model=ctx.model,
                now=now,
            )
            out.annotated_ids.append(item["id"])
            out.task_ids.extend(suggest_tasks(ctx.conn, item["id"], entry.action_items))
        ctx.conn.execute("COMMIT")
    except Exception:
        ctx.conn.execute("ROLLBACK")
        raise
    return out
