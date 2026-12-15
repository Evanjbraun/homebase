"""Deterministic judgments for item kinds whose meaning is certain.

These kinds never reach a model, in triage or from the agent collector:

- pr_review: someone asked you to review a PR. The action is always "review it".
- pr_changes: a reviewer requested changes on your PR. The action is always "make them".
- pr_ci: checks are failing on your PR. The action is always "fix them".
- meeting: a calendar event. It shows in Next Up by time; attending isn't a task.

Each PR kind also names the handoff your coding agent can start on it (handoff.py).

Everything else (DMs, mentions, email, announcements, tickets) needs judgment and goes
to Haiku.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db import utcnow
from .annotate import suggest_tasks, write_annotation
from .schemas import ActionItem

RULE_KINDS = frozenset({"pr_review", "pr_changes", "pr_ci", "meeting"})
RULES_PROVIDER = "rules"  # stored as the annotation's provider
_PREFIX = re.compile(r"^(Review requested|Changes requested|Checks failing):\s*")


@dataclass(frozen=True)
class RuleJudgment:
    priority: str
    needs_reply: bool
    category: str
    summary: str
    reason: str
    action_items: list[ActionItem] = field(default_factory=list)
    action: str | None = None


def judge(kind: str, title: str) -> RuleJudgment | None:
    """The judgment for an item of a rule kind, or None if it needs a model."""
    subject = _PREFIX.sub("", title or "").strip() or "(untitled)"
    if kind == "pr_review":
        return RuleJudgment(
            "p1", False, "review", f"Review requested: {subject}"[:140], "review request (rule)",
            [ActionItem(title=f"Review {subject}"[:200], confidence=1.0)], "review_pr",
        )  # fmt: skip
    if kind == "pr_changes":
        return RuleJudgment(
            "p1", False, "review", f"Changes requested: {subject}"[:140], "changes requested",
            [ActionItem(title=f"Address review: {subject}"[:200], confidence=1.0)],
            "address_review",
        )  # fmt: skip
    if kind == "pr_ci":
        return RuleJudgment(
            "p1", False, "incident", f"Checks failing: {subject}"[:140], "failing checks (rule)",
            [ActionItem(title=f"Fix failing checks: {subject}"[:200], confidence=1.0)], "fix_ci",
        )  # fmt: skip
    if kind == "meeting":
        return RuleJudgment("p2", False, "meeting", subject[:140], "calendar event (rule)")
    return None


def apply_rules(
    conn: sqlite3.Connection, item_ids: list[int] | None = None
) -> tuple[list[int], list[int]]:
    """Judge every rule-kind item that has no current judgment (or only those in item_ids).

    Plain code, no model: runs right after sync, so the kill switch and quiet hours
    don't hold it back. Returns (annotated item ids, suggested task ids).
    """
    if item_ids is not None and not item_ids:
        return [], []
    sql = (
        "SELECT i.id, i.kind, i.title, i.content_hash FROM items i"
        " LEFT JOIN annotations a ON a.item_id = i.id"
        f" WHERE i.kind IN ({','.join('?' * len(RULE_KINDS))})"
        " AND (a.item_id IS NULL OR a.item_hash != i.content_hash)"
    )
    params: list[Any] = sorted(RULE_KINDS)
    if item_ids is not None:
        sql += f" AND i.id IN ({','.join('?' * len(item_ids))})"
        params += item_ids
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return [], []
    annotated: list[int] = []
    task_ids: list[int] = []
    now = utcnow()
    conn.execute("BEGIN")
    try:
        for r in rows:
            j = judge(r["kind"], r["title"])
            if j is None:
                continue
            write_annotation(
                conn, r["id"], r["content_hash"], j, provider=RULES_PROVIDER, model=None, now=now
            )
            annotated.append(r["id"])
            task_ids.extend(suggest_tasks(conn, r["id"], j.action_items))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return annotated, task_ids
