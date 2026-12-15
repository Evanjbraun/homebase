"""Item kinds with a certain meaning are judged by code and never reach a model."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from homebase.brain.providers.fake import FakeProvider
from homebase.brain.rules import apply_rules, judge

from .test_collector import NOW, Env, answer, item
from .test_scheduler import make, run


def test_rule_judgments() -> None:
    review = judge("pr_review", "Review requested: acme/api#12 Rate limits")
    assert review and review.priority == "p1" and not review.needs_reply
    assert [a.title for a in review.action_items] == ["Review acme/api#12 Rate limits"]
    ci = judge("pr_ci", "Checks failing: acme/api#9 Auth client")
    assert ci and ci.category == "incident"
    assert [a.title for a in ci.action_items] == ["Fix failing checks: acme/api#9 Auth client"]
    meeting = judge("meeting", "Q1 roadmap review")
    assert meeting and meeting.action_items == [] and meeting.category == "meeting"
    assert judge("dm", "hey") is None and judge("email", "x") is None  # need judgment


def test_sync_applies_rules_without_a_model_even_with_the_kill_switch(tmp_path: Path) -> None:
    p = FakeProvider()
    s = make(tmp_path, provider=p)
    s.settings.set("ai.kill_switch", True)
    run(s, "sync:demo")
    rows = s.conn.execute(
        "SELECT i.kind, a.provider FROM items i JOIN annotations a ON a.item_id = i.id"
    ).fetchall()
    assert sorted(r["kind"] for r in rows) == [
        "meeting",
        "meeting",
        "pr_changes",
        "pr_ci",
        "pr_review",
    ]
    assert {r["provider"] for r in rows} == {"rules"} and p.calls == 0
    titles = {r[0] for r in s.conn.execute("SELECT title FROM tasks")}
    assert any(t.startswith("Review ") for t in titles)
    assert any(t.startswith("Fix failing checks: ") for t in titles)
    assert any(t.startswith("Address review: ") for t in titles)
    assert apply_rules(s.conn) == ([], [])  # nothing left to judge


def test_collected_meetings_use_the_rule_not_the_model(tmp_path: Path) -> None:
    ev = item(
        "ev1",
        kind="meeting",
        received_at=(NOW + timedelta(hours=2)).isoformat(),
        priority="p0",
        action_items=[{"title": "Attend the meeting", "due": None, "confidence": 0.9}],
    )
    env = Env(tmp_path, FakeProvider(agent_output=answer(cal=[ev])))
    env.collect()
    row = env.conn.execute("SELECT priority, provider FROM annotations").fetchone()
    assert (row["priority"], row["provider"]) == ("p2", "rules")
    assert env.count("tasks") == 0


def test_triage_skips_rule_kinds(tmp_path: Path) -> None:
    p = FakeProvider()
    s = make(tmp_path, provider=p)
    run(s, "sync:demo")
    asyncio.run(s.run_job("triage", "manual", chain=False))
    prompt_kinds = s.conn.execute(
        "SELECT COUNT(*) FROM annotations WHERE provider = 'fake'"
    ).fetchone()[0]
    assert prompt_kinds == 9 and p.calls == 1  # 13 demo items - 4 judged by rules
