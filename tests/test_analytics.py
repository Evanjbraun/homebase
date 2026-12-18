from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase import store
from homebase.analytics.budgets import Budget, blocking_budget, evaluate, parse_budgets, window
from homebase.analytics.collector import record_usage
from homebase.analytics.pricing import DEFAULT_PRICING, Pricing
from homebase.analytics.rollup import rebuild_days
from homebase.analytics.transcripts import TranscriptIngestor
from homebase.brain.providers.base import Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.connectors.demo import DemoConnector
from homebase.db import open_db
from homebase.scheduler import Scheduler
from homebase.settings import RuntimeSettings, load_config

NOW = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)


def ts(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def pricing(tmp_path: Path) -> Pricing:
    p = tmp_path / "pricing.toml"
    p.write_text(DEFAULT_PRICING, encoding="utf-8")
    return Pricing(p)


# ---------------------------------------------------------------- pricing


def test_cost_reported_computed_and_unknown(pricing: Pricing) -> None:
    # computed: opus 4/20/0.20 per MTok; cache write falls back to 1.25x input
    c = pricing.cost(
        "claude-opus-5-5",
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_tokens=1_000_000,
        cache_write_tokens=1_000_000,
    )
    assert c == pytest.approx(4 + 2 + 0.20 + 5.0)
    assert pricing.cost("claude-opus-5-5[1m]", input_tokens=10**6, output_tokens=0) == 4
    assert pricing.cost(
        "claude-haiku-5-5", input_tokens=0, output_tokens=0, cache_read_tokens=10**6
    ) == pytest.approx(0.10)  # falls back to input
    assert pricing.cost("gpt-6.1", input_tokens=10**6, output_tokens=0) is None  # unknown
    assert pricing.public()["last_verified"] == "2026-12-07"


def test_collector_prefers_reported_cost(tmp_path: Path, pricing: Pricing) -> None:
    conn = open_db(tmp_path / "t.db")
    reported = Usage(1000, 1000, cost_usd=0.5, cost_source="reported")
    computed = Usage(1000, 1000)
    unknown = Usage(1000, 1000)
    record_usage(
        conn,
        reported,
        origin="homebase",
        feature="triage",
        provider="claude_cli",
        model="claude-opus-5-5",
        pricing=pricing,
    )
    record_usage(
        conn,
        computed,
        origin="homebase",
        feature="triage",
        provider="codex_cli",
        model="claude-opus-5-5",
        pricing=pricing,
    )
    record_usage(
        conn,
        unknown,
        origin="homebase",
        feature="triage",
        provider="codex_cli",
        model="mystery",
        pricing=pricing,
    )
    rows = [
        tuple(r)
        for r in conn.execute(
            "SELECT cost_source, ROUND(cost_usd, 6) FROM usage_events ORDER BY id"
        )
    ]
    assert rows == [("reported", 0.5), ("computed", 0.024), ("none", None)]


def test_broken_pricing_file_is_reported(tmp_path: Path) -> None:
    p = tmp_path / "pricing.toml"
    p.write_text("models = [broken", encoding="utf-8")
    pr = Pricing(p)
    assert pr.error and pr.cost("claude-opus-5-5", input_tokens=1, output_tokens=1) is None


# ---------------------------------------------------------------- transcripts


def claude_line(
    msg_id: str, minutes_ago: float, out: int = 100, model: str = "claude-opus-5-5", **extra: Any
) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "sessionId": "sess-1",
            "cwd": "C:/code/acme-api",
            "timestamp": ts(minutes_ago),
            **extra,
            "message": {
                "id": msg_id,
                "model": model,
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": out,
                    "cache_creation_input_tokens": 1000,
                    "cache_read_input_tokens": 50_000,
                    "output_tokens_details": {"thinking_tokens": 7},
                },
            },
        }
    )


def codex_token_count(total: int, cached: int, minutes_ago: float) -> str:
    return json.dumps(
        {
            "type": "event_msg",
            "timestamp": ts(minutes_ago),
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": total - 100,
                        "cached_input_tokens": cached,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 100,
                        "reasoning_output_tokens": 20,
                        "total_tokens": total,
                    }
                },
                "rate_limits": {
                    "primary": {
                        "used_percent": 12.0,
                        "window_minutes": 10080,
                        "resets_at": 1796911146,
                    }
                },
            },
        }
    )


def setup_home(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    cl = home / ".claude" / "projects" / "C--code-acme-api" / "sess-1.jsonl"
    cx = (
        home
        / ".codex"
        / "sessions"
        / "2026"
        / "12"
        / "07"
        / "rollout-2026-12-07T10-00-00-01a23cfd-9ee2-7323-82b8-d3b48ec24653.jsonl"
    )
    cl.parent.mkdir(parents=True)
    cx.parent.mkdir(parents=True)
    return home, cl, cx


def ingestor(tmp_path: Path, home: Path, pricing: Pricing) -> TranscriptIngestor:
    return TranscriptIngestor(tmp_path / "t.db", pricing, home=home, now=lambda: NOW)


def events(conn: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM usage_events ORDER BY at, id")]


def test_claude_usage_counts_each_message_id_once(tmp_path: Path, pricing: Pricing) -> None:
    home, cl, _ = setup_home(tmp_path)
    cl.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "timestamp": ts(30), "message": {"content": "hi"}}),
                claude_line("msg_A", 29),
                claude_line("msg_A", 29),
                claude_line("msg_A", 29),  # 3 blocks
                claude_line("msg_B", 20, isSidechain=True),  # subagents cost tokens too
                claude_line(
                    "msg_S", 19, model="<synthetic>"
                ),  # local placeholder: not a model call
            ]
        )
        + "\n"
    )
    conn = open_db(tmp_path / "t.db")
    r = ingestor(tmp_path, home, pricing).run(conn)
    ev = events(conn)
    assert r.events == 2 and [e["dedupe_key"] for e in ev] == ["cc:msg_A", "cc:msg_B"]
    e = ev[0]
    assert (
        e["input_tokens"],
        e["output_tokens"],
        e["cache_write_tokens"],
        e["cache_read_tokens"],
        e["reasoning_tokens"],
    ) == (10, 100, 1000, 50_000, 7)
    assert e["origin"] == "agent_session" and e["provider"] == "claude_code"
    assert e["agent_session_id"] == "sess-1" and e["project_path"] == "C:/code/acme-api"
    assert e["cost_source"] == "computed" and e["estimated"] == 0


def test_codex_cumulative_deltas_repeats_and_cached(tmp_path: Path, pricing: Pricing) -> None:
    home, _, cx = setup_home(tmp_path)
    cx.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": ts(60),
                        "payload": {
                            "id": "01a23cfd-9ee2-7323-82b8-d3b48ec24653",
                            "cwd": "C:/code/infra",
                        },
                    }
                ),
                json.dumps(
                    {"type": "turn_context", "timestamp": ts(60), "payload": {"model": "gpt-6.1"}}
                ),
                codex_token_count(18_034, 12_288, 50),
                codex_token_count(18_034, 12_288, 49),  # re-emitted on a rate-limit refresh
                codex_token_count(44_752, 30_000, 40),
                json.dumps(
                    {
                        "type": "token_usage_record",
                        "timestamp": ts(40),
                        "payload": {"usage": {"total_tokens": 26_718}},
                    }
                ),  # same request: ignored
            ]
        )
        + "\n"
    )
    conn = open_db(tmp_path / "t.db")
    r = ingestor(tmp_path, home, pricing).run(conn)
    ev = events(conn)
    assert r.events == 2 and sum(e["total_tokens"] for e in ev) == 44_752
    first = ev[0]
    assert first["cache_read_tokens"] == 12_288
    assert first["input_tokens"] == 18_034 - 100 - 12_288  # input excludes cached input
    assert first["model"] == "gpt-6.1" and first["cost_source"] == "none"  # not in pricing
    assert first["project_path"] == "C:/code/infra"
    assert r.rate_limits["codex"]["primary"]["used_percent"] == 12.0


def test_incremental_append_partial_line_truncate_and_restart(
    tmp_path: Path, pricing: Pricing
) -> None:
    home, cl, _ = setup_home(tmp_path)
    conn = open_db(tmp_path / "t.db")

    def write(path: Path, text: str) -> None:  # bytes: real transcripts use LF, not CRLF
        path.write_bytes(text.encode())

    write(cl, claude_line("m1", 30) + "\n" + claude_line("m2", 29)[:40])  # 2nd line partial
    ing = ingestor(tmp_path, home, pricing)
    assert ing.run(conn).events == 1
    off = conn.execute("SELECT byte_offset FROM transcript_offsets").fetchone()[0]
    assert off == len((claude_line("m1", 30) + "\n").encode())  # stops at last newline

    write(cl, claude_line("m1", 30) + "\n" + claude_line("m2", 29) + "\n")  # line completed
    assert ing.run(conn).events == 1
    assert ing.run(conn).events == 0  # nothing new

    # restart: a brand-new ingestor over the same DB must not double count
    assert ingestor(tmp_path, home, pricing).run(conn).events == 0

    # rotation/truncation: file shrinks and is rewritten -> re-read from 0, dedupe holds
    write(cl, claude_line("m2", 29) + "\n" + claude_line("m3", 10) + "\n")
    assert ing.run(conn).events == 1
    assert [e["dedupe_key"] for e in events(conn)] == ["cc:m1", "cc:m2", "cc:m3"]


def test_backfill_window_sets_baseline_without_counting(tmp_path: Path, pricing: Pricing) -> None:
    home, cl, cx = setup_home(tmp_path)
    old = 60 * 24 * 40  # 40 days ago, outside the 30-day window
    cl.write_text(claude_line("old", old) + "\n" + claude_line("new", 5) + "\n")
    cx.write_text(
        "\n".join([codex_token_count(500_000, 0, old), codex_token_count(510_000, 0, 5)]) + "\n"
    )
    conn = open_db(tmp_path / "t.db")
    ingestor(tmp_path, home, pricing).run(conn)
    ev = events(conn)
    assert [e["dedupe_key"] for e in ev if e["provider"] == "claude_code"] == ["cc:new"]
    (cx_ev,) = [e for e in ev if e["provider"] == "codex"]
    assert cx_ev["total_tokens"] == 10_000  # only the in-window increase


# ---------------------------------------------------------------- rollups


def test_rollup_by_local_day(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    # 03:30 UTC on Dec 7 is still Dec 6 in New York
    for at, tok in (
        ("2026-12-07T03:30:00+00:00", 100),
        ("2026-12-07T15:00:00+00:00", 50),
        ("2026-12-07T16:00:00+00:00", 25),
    ):
        record_usage(
            conn,
            Usage(tok, 0),
            origin="homebase",
            feature="triage",
            provider="fake",
            model="fake",
            at=at,
        )
    rebuild_days(conn, {"2026-12-06", "2026-12-07"}, "America/New_York")
    rows = {
        r[0]: (r[1], r[2])
        for r in conn.execute("SELECT date, runs, total_tokens FROM usage_daily ORDER BY date")
    }
    assert rows == {"2026-12-06": (1, 100), "2026-12-07": (2, 75)}
    rebuild_days(conn, {"2026-12-07"}, "America/New_York")  # idempotent
    assert conn.execute("SELECT SUM(total_tokens) FROM usage_daily").fetchone()[0] == 175


# ---------------------------------------------------------------- budgets


def test_parse_budgets_validation() -> None:
    budgets, errors = parse_budgets(
        [
            {"scope": "global", "period": "day", "tokens": 1000},
            {"scope": "origin:agents", "period": "week", "usd": 5, "on_exceed": "warn"},
            {"scope": "nonsense", "period": "day", "tokens": 1},
            {"scope": "global", "period": "day"},
        ]
    )
    assert [b.scope for b in budgets] == ["global", "origin:agents"] and len(errors) == 2


def test_window_periods() -> None:
    t = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)  # a Wednesday
    assert window("day", t, "UTC")[2] == "day:2026-12-09"
    assert window("week", t, "UTC")[2] == "week:2026-12-07"
    assert window("month", t, "UTC")[:2] == (
        "2026-12-01T00:00:00+00:00",
        "2027-01-01T00:00:00+00:00",
    )


def test_thresholds_fire_once_per_period(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    b = [Budget("global", "day", tokens=1000)]

    def add(tok: int, at: datetime) -> None:
        record_usage(
            conn,
            Usage(tok, 0),
            origin="agent_session",
            feature="agent",
            provider="claude_code",
            model="m",
            at=at.isoformat(),
        )

    add(600, NOW)
    _, alerts = evaluate(conn, b, NOW, "UTC")
    assert [a["threshold"] for a in alerts] == [50]
    add(500, NOW)
    statuses, alerts = evaluate(conn, b, NOW, "UTC")
    assert [a["threshold"] for a in alerts] == [80, 100] and statuses[0]["exceeded"]
    assert evaluate(conn, b, NOW, "UTC")[1] == []  # already alerted this period
    tomorrow = NOW + timedelta(days=1)
    add(1200, tomorrow)
    assert [a["threshold"] for a in evaluate(conn, b, tomorrow, "UTC")[1]] == [50, 80, 100]


def test_blocking_only_pauses_matching_homebase_jobs(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    record_usage(
        conn,
        Usage(5000, 0),
        origin="homebase",
        feature="triage",
        provider="codex_cli",
        model="m",
        at=NOW.isoformat(),
    )
    budgets = [
        Budget("feature:triage", "day", tokens=1000),
        Budget("provider:claude_cli", "day", tokens=10),
        Budget("feature:digest", "day", tokens=1, on_exceed="warn"),
    ]
    kw: dict[str, Any] = {"now": NOW, "tz": "UTC"}
    assert blocking_budget(conn, budgets, provider="codex_cli", feature="triage", **kw)
    assert blocking_budget(conn, budgets, provider="codex_cli", feature="digest", **kw) is None


def test_scheduler_skips_job_when_budget_exhausted(tmp_path: Path) -> None:
    config = load_config(tmp_path, demo=True)
    config.raw["budgets"] = [{"scope": "feature:triage", "period": "day", "tokens": 1}]
    conn = open_db(config.db_path)
    settings = RuntimeSettings(conn, config)
    settings.set("hours.quiet", "")
    from homebase.analytics.service import AnalyticsService

    async def noop(_: str, __: Any) -> int:
        return 0

    analytics = AnalyticsService(conn, config, settings, noop)
    store.ensure_connector(conn, "demo")
    p = FakeProvider()
    s = Scheduler(
        conn,
        config,
        settings,
        [DemoConnector()],
        {"fake": p},
        noop,
        profile=lambda: "",
        analytics=analytics,
    )
    s.seed_jobs()
    asyncio.run(s.run_job("sync:demo", "manual", chain=False))
    settings.set("triage.batch_size", 2)
    first = asyncio.run(s.run_job("triage", "manual", chain=False))
    assert first["status"] == "ok"  # under budget: runs, and its usage pushes it over
    second = asyncio.run(s.run_job("triage", "manual", chain=False))
    assert second["status"] == "skipped_budget" and p.calls == 1
    digest = asyncio.run(s.run_job("digest", "manual", chain=False))
    assert digest["status"] == "ok"  # different feature: not covered by this budget


# ---------------------------------------------------------------- API


def test_demo_analytics_api(demo_client: TestClient) -> None:
    data = demo_client.get("/api/analytics", params={"stack": "origin"}).json()
    assert len(data["daily"]) == 30 and data["kpis"]["d30"]["tokens"] > 0
    assert set(data["stack_keys"]) <= {"homebase", "agent_session"}
    assert data["top_sessions"] and data["by_project"]
    assert data["meta"]["pricing"]["last_verified"] == "2026-12-07"
    # codex demo usage isn't in pricing.toml: honest "unpriced" share, no invented cost
    assert data["kpis"]["d30"]["pct_unpriced"] > 0
    only_codex = demo_client.get("/api/analytics", params={"provider": "codex"}).json()
    assert {r["key"] for r in only_codex["by_provider"]} == {"codex"}
    assert (
        demo_client.get(
            "/api/analytics", params={"start": "2026-12-10", "end": "2026-12-01"}
        ).status_code
        == 422
    )
    assert demo_client.get("/api/analytics", params={"end": "garbage"}).status_code == 422


def test_csv_export_has_counts_not_content(demo_client: TestClient) -> None:
    r = demo_client.get("/api/analytics.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    header = r.text.splitlines()[0].split(",")
    assert "total_tokens" in header and not {"body", "title", "prompt", "text"} & set(header)
    assert len(r.text.splitlines()) > 100


def test_spend_in_snapshot(demo_client: TestClient) -> None:
    spend = demo_client.get("/api/snapshot").json()["payload"]["spend"]
    assert len(spend["series"]) == 14 and spend["tokens"] >= 0
