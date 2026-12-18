"""Agent collector: config guardrails, windows, storing what the agent returns, the
read-only CLI run, the scheduler job, and the Connectors API. Fixtures only."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase import profile, store
from homebase.brain.context import BrainContext
from homebase.brain.providers import claude_cli
from homebase.brain.providers.base import ProviderError
from homebase.brain.providers.fake import FakeProvider
from homebase.collector import (
    CollectorConfig,
    CollectorSource,
    classify_tool,
    known_tools,
    load_collector_config,
    register_sources,
    run_collect,
    thin_first_read,
    tool_server,
    upsert_server,
    window_for,
    write_word,
)
from homebase.db import open_db
from homebase.scheduler import Scheduler
from homebase.settings import RuntimeSettings, load_config

from .conftest import BASE, PORT, TOKEN

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
SLACK_TOOLS = ["mcp__claude_ai_Slack__slack_search_messages", "mcp__claude_ai_Slack__read_thread"]
CAL_TOOLS = ["mcp__claude_ai_Google_Calendar__list_events"]

CONFIG = {
    "collector": {
        "enabled": True,
        "sources": [
            {
                "name": "slack",
                "tools": SLACK_TOOLS,
                "kinds": ["dm", "mention", "announcement"],
                "look_for": "DMs and @mentions of me",
            },
            {
                "name": "calendar",
                "tools": CAL_TOOLS,
                "kinds": ["meeting"],
                "window": "upcoming",
                "look_for": "My meetings",
            },
        ],
    }
}


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def item(ext: str, **kw: Any) -> dict[str, Any]:
    base = {
        "external_id": ext,
        "kind": "dm",
        "title": f"DM {ext}",
        "body": "Can you review the rollout plan before 3pm?",
        "author": "Dana Ortiz",
        "url": f"https://example.slack.com/archives/D1/p{ext}",
        "thread_id": None,
        "received_at": (NOW - timedelta(hours=1)).isoformat(),
        "priority": "p1",
        "needs_reply": True,
        "category": "request",
        "summary": "Dana wants a review of the rollout plan before 3pm.",
        "reason": "manager ask due today",
        "action_items": [{"title": f"Review rollout plan {ext}", "due": None, "confidence": 0.9}],
    }
    return {**base, **kw}


def answer(slack: list[dict[str, Any]] | None = None, cal: list[dict[str, Any]] | None = None,
           **status: Any) -> dict[str, Any]:  # fmt: skip
    return {
        "sources": [
            {"source": "slack", "status": status.get("slack", "ok"), "message": None,
             "items": slack or []},
            {"source": "calendar", "status": status.get("calendar", "ok"), "message": None,
             "items": cal or []},
        ]
    }  # fmt: skip


class Env:
    def __init__(self, tmp_path: Path, provider: FakeProvider, raw: dict[str, Any] = CONFIG):
        config = load_config(tmp_path)
        self.conn = open_db(config.db_path)
        self.settings = RuntimeSettings(self.conn, config)
        self.settings.set("hours.timezone", "UTC")
        self.cfg = load_collector_config(raw)
        register_sources(self.conn, self.cfg)
        self.provider = provider
        self.clock = Clock(NOW)

    def collect(self) -> Any:
        ctx = BrainContext(
            self.conn, self.settings, self.provider, "haiku", "PROFILE", "collect", clock=self.clock
        )
        return asyncio.run(run_collect(ctx, self.cfg, self.cfg.sources))

    def connector(self, cid: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM connectors WHERE id = ?", (cid,)).fetchone()

    def count(self, table: str, where: str = "1") -> int:
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0])


# ---------------------------------------------------------------- config guardrails


@pytest.mark.parametrize(
    ("tool", "verb"),
    [
        ("mcp__claude_ai_Slack__slack_send_message", "send"),
        ("mcp__jira__createIssue", "create"),
        ("mcp__gmail__create_draft", "create"),
        ("mcp__claude_ai_Gmail__trash_thread", "trash"),
        ("mcp__slack__add_reaction", "add"),
        ("mcp__slack__search_messages", None),
        ("mcp__slack__get_pinned_messages", None),
        ("mcp__claude_ai_Google_Calendar__list_events", None),
        ("mcp__jira__getIssueComments", None),
    ],
)
def test_write_word_matches_whole_words(tool: str, verb: str | None) -> None:
    assert write_word(tool) == verb


def test_config_loads_sources_and_refuses_writes() -> None:
    raw = {
        "collector": {
            "enabled": True,
            "every_minutes": 2,
            "sources": [
                *CONFIG["collector"]["sources"],
                {"name": "bad", "tools": ["mcp__slack__send_message"], "look_for": "x"},
                {"name": "shell", "tools": ["Bash"], "look_for": "x"},
                {"name": "nolook", "tools": SLACK_TOOLS},
                {"name": "slack", "tools": SLACK_TOOLS, "look_for": "again"},
                "not a table",
            ],
        }
    }
    cfg = load_collector_config(raw)
    assert [s.id for s in cfg.sources] == ["agent:slack", "agent:calendar"]
    assert cfg.source("agent:calendar").window == "upcoming"  # type: ignore[union-attr]
    broken = dict(cfg.broken)
    assert "looks like a write tool ('send')" in broken["agent:bad"]
    assert "isn't an MCP tool name" in broken["agent:shell"]
    assert "look_for" in broken["agent:nolook"]
    assert "agent:slack-dup" in broken and "agent:source-7" in broken
    assert "every_minutes" in broken["agent:config"] and cfg.every_minutes == 30  # the default
    assert not load_collector_config({}).active
    assert not load_collector_config(
        {"collector": {**CONFIG["collector"], "enabled": False}}
    ).active


def test_windows_first_run_overlap_and_24h_cap() -> None:
    new = CollectorSource("slack", tuple(SLACK_TOOLS), "x")
    assert window_for(new, None, NOW).since == NOW - timedelta(hours=24)
    last = (NOW - timedelta(minutes=15)).isoformat()
    assert window_for(new, last, NOW).since == NOW - timedelta(minutes=20)  # 5 min overlap
    stale = (NOW - timedelta(days=3)).isoformat()
    assert window_for(new, stale, NOW).since == NOW - timedelta(hours=24)  # never further back
    cal = CollectorSource("cal", tuple(CAL_TOOLS), "x", window="upcoming")
    w = window_for(cal, last, NOW)
    assert (w.since, w.until) == (NOW, NOW + timedelta(hours=24))


# ---------------------------------------------------------------- run_collect


def test_collect_stores_items_annotations_and_suggested_tasks(tmp_path: Path) -> None:
    meeting = item(
        "ev1",
        kind="meeting",
        title="Rollout sync",
        received_at=(NOW + timedelta(hours=2)).isoformat(),
        url="https://meet.google.com/abc",
        action_items=[],
        priority="p2",
        category="meeting",
    )
    fake = FakeProvider(
        agent_output=answer(
            slack=[
                item("1"),
                item("2", action_items=[{"title": "Maybe", "due": None, "confidence": 0.2}]),
                item("old", received_at=(NOW - timedelta(hours=30)).isoformat()),
                item("wrongkind", kind="email"),
                item("evil", url="javascript:alert(1)", action_items=[]),
            ],
            cal=[meeting],
        )
    )
    env = Env(tmp_path, fake)
    out = env.collect()

    rows = {r["external_id"]: r for r in env.conn.execute("SELECT * FROM items")}
    assert set(rows) == {"1", "2", "evil", "ev1"}  # 30 h old and wrong kind are dropped
    assert rows["1"]["source"] == "agent:slack" and rows["ev1"]["kind"] == "meeting"
    assert rows["evil"]["url"] is None  # only http(s) links are kept
    assert env.count("annotations") == 4
    titles = [r["title"] for r in env.conn.execute("SELECT title FROM tasks")]
    assert titles == ["Review rollout plan 1"]  # low-confidence suggestion skipped
    assert env.conn.execute("SELECT status, origin FROM tasks").fetchone()[:] == ("suggested", "ai")
    assert any("older than the window" in n and "kind email" in n for n in out.notes)
    for cid in ("agent:slack", "agent:calendar"):
        c = env.connector(cid)
        assert c["health"] == "ok" and c["last_sync_at"] and c["cursor"] == "2026-12-14T15:00:00Z"
    req = fake.agent_requests[0]
    assert req["allowed_tools"] == sorted(SLACK_TOOLS + CAL_TOOLS)
    assert "received at or after 2026-12-13T15:00:00Z" in req["prompt"]  # first run: 24 h


def test_next_run_reads_since_last_run_and_first_capture_wins(tmp_path: Path) -> None:
    fake = FakeProvider(agent_output=answer(slack=[item("1")]))
    env = Env(tmp_path, fake)
    env.collect()
    env.clock.t = NOW + timedelta(minutes=15)
    reworded = item("1", title="Dana: rollout plan?", action_items=[
        {"title": "Look at the rollout plan", "due": None, "confidence": 0.9}])  # fmt: skip
    fresh = item("3", received_at=(NOW + timedelta(minutes=10)).isoformat())
    stale = item("4", received_at=(NOW - timedelta(hours=1)).isoformat())  # before the window
    fake.agent_output = answer(slack=[reworded, fresh, stale])
    out = env.collect()
    assert "received at or after 2026-12-14T14:55:00Z" in fake.agent_requests[1]["prompt"]
    assert env.count("items", "source = 'agent:slack'") == 2
    assert (
        env.conn.execute("SELECT title FROM items WHERE external_id = '1'").fetchone()[0] == "DM 1"
    )
    assert env.count("tasks") == 2  # no second suggestion for item 1
    assert len(out.changed_ids) == 1


def test_failed_source_keeps_its_cursor_others_advance(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_output={
            "sources": [
                {
                    "source": "slack",
                    "status": "needs_auth",
                    "message": "Slack isn't connected",
                    "items": [item("1")],
                },
                {"source": "mystery", "status": "ok", "message": None, "items": []},
            ]
        }  # fmt: skip
    )
    env = Env(tmp_path, fake)
    out = env.collect()
    slack, cal = env.connector("agent:slack"), env.connector("agent:calendar")
    assert (slack["health"], slack["health_msg"]) == ("needs_auth", "Slack isn't connected")
    assert slack["cursor"] is None and env.count("items") == 0  # items of a failed source ignored
    assert cal["health"] == "error" and "returned nothing" in cal["health_msg"]
    assert out.all_failed and any("mystery" in n for n in out.notes)


def test_missing_tools_mark_the_source_unhealthy(tmp_path: Path) -> None:
    class NoSlack(FakeProvider):
        async def run_agent(self, prompt: str, **kw: Any) -> Any:  # type: ignore[override]
            run = await super().run_agent(prompt, **kw)
            run.available_tools = CAL_TOOLS
            return run

    env = Env(tmp_path, NoSlack(agent_output=answer(slack=[item("1")])))
    env.collect()
    slack = env.connector("agent:slack")
    assert slack["health"] == "error" and "tools not available" in slack["health_msg"]
    assert env.connector("agent:calendar")["health"] == "ok"


def test_provider_error_fails_every_source_without_moving_cursors(tmp_path: Path) -> None:
    env = Env(tmp_path, FakeProvider(fail_with=ProviderError("rate_limited", "usage limit")))
    with pytest.raises(ProviderError):
        env.collect()
    for cid in ("agent:slack", "agent:calendar"):
        c = env.connector(cid)
        assert c["health"] == "error" and "rate_limited" in c["health_msg"] and c["cursor"] is None


def test_upcoming_events_that_disappear_are_resolved(tmp_path: Path) -> None:
    ev = item("ev1", kind="meeting", received_at=(NOW + timedelta(hours=3)).isoformat(),
               action_items=[])  # fmt: skip
    fake = FakeProvider(agent_output=answer(cal=[ev]))
    env = Env(tmp_path, fake)
    env.collect()
    moved = {**ev, "received_at": (NOW + timedelta(hours=4)).isoformat()}
    fake.agent_output = answer(cal=[moved])
    env.collect()
    start = env.conn.execute("SELECT received_at FROM items WHERE external_id = 'ev1'").fetchone()
    assert start[0] == "2026-12-14T19:00:00+00:00"  # updates allowed for upcoming sources
    fake.agent_output = answer(cal=[])  # cancelled
    env.collect()
    assert store.list_items(env.conn) == []


# ---------------------------------------------------------------- the real CLI path (stub)

STUB = r"""
import json, os, sys, pathlib
args = sys.argv[1:]
log = pathlib.Path(__file__).with_name("argv.json")
if args == ["--version"]:
    print("9.9.9 (stub)"); sys.exit(0)
if args == ["--help"]:
    print(HELP); sys.exit(0)
mcp = args[args.index("--mcp-config") + 1] if "--mcp-config" in args else None
mcp_text = pathlib.Path(mcp).read_text() if mcp and os.path.exists(mcp) else None
log.write_text(json.dumps({"argv": args, "stdin": sys.stdin.read(),
                           "tool_search": os.environ.get("ENABLE_TOOL_SEARCH"),
                           "nonblocking": os.environ.get("MCP_CONNECTION_NONBLOCKING"),
                           "cwd": os.getcwd(), "mcp": mcp_text}))
print(OUT)
"""

AGENT_HELP = (
    "  -p, --print\n  --tools <tools...>\n  --json-schema <schema>\n  --strict-mcp-config\n"
    "  --system-prompt <prompt>\n  --no-session-persistence\n"
    "  --allowedTools, --allowed-tools <tools...>\n"
    '  --permission-mode <mode>  (choices: "acceptEdits", "dontAsk", "plan")\n'
    "  --setting-sources <sources>\n  --mcp-config <configs...>\n  --verbose\n"
    "  --max-budget-usd <amount>\n"
)


def _stub(tmp: Path, out: str, help_text: str = AGENT_HELP) -> str:
    script = tmp / "stub.py"
    script.write_text(STUB.replace("HELP", repr(help_text)).replace("OUT", repr(out)))
    if sys.platform == "win32":
        launcher = tmp / "stub.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        launcher = tmp / "stub"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return str(launcher)


def _stream(*calls: tuple[str, bool], structured: Any = None) -> str:
    events: list[dict[str, Any]] = [
        {
            "type": "system",
            "subtype": "init",
            "tools": [*SLACK_TOOLS, "mcp__claude_ai_Slack__slack_send_message"],
            "mcp_servers": [{"name": "claude.ai Slack", "status": "connected"}],
        }
    ]
    for i, (name, ok) in enumerate(calls):
        use = {"type": "tool_use", "id": f"t{i}", "name": name, "input": {}}
        result = {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": not ok, "content": "x"}
        events.append({"type": "assistant", "message": {"content": [use]}})
        events.append({"type": "user", "message": {"content": [result]}})
    events.append(
        {
            "type": "result",
            "is_error": False,
            "result": "",
            "structured_output": structured or {"sources": []},
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "total_cost_usd": 0.01,
            "modelUsage": {"claude-haiku-5-5": {}},
        }
    )
    return "\n".join(json.dumps(e) for e in events)


def _run_agent(binary: str, **kw: Any) -> Any:
    p = claude_cli.ClaudeCLI(binary=binary)
    args: dict[str, Any] = {
        "system": "SYS",
        "schema": {"type": "object"},
        "model": "claude-haiku-5-5",
        "timeout_s": 30,
        "allowed_tools": SLACK_TOOLS,
        **kw,
    }
    return asyncio.run(p.run_agent("SOURCES", **args))


def test_claude_agent_run_is_read_only(tmp_path: Path) -> None:
    out = _stream((SLACK_TOOLS[0], True), ("mcp__claude_ai_Slack__slack_send_message", False))
    run = _run_agent(_stub(tmp_path, out), mcp_config="C:/data/mcp.json", max_usd=0.5)
    rec = json.loads((tmp_path / "argv.json").read_text())
    argv = rec["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # no built-in tools
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--allowedTools") + 1] == ",".join(SLACK_TOOLS)
    assert argv[argv.index("--setting-sources") + 1] == "project"  # no user allow rules
    assert argv[argv.index("--mcp-config") + 1] == "C:/data/mcp.json"
    assert argv[argv.index("--max-budget-usd") + 1] == "0.50"
    assert "--strict-mcp-config" not in argv and "stream-json" in argv and "--verbose" in argv
    assert rec["stdin"] == "SOURCES" and rec["tool_search"] == "false"
    # the denied send attempt is recorded, not fatal: the CLI refused it
    assert [(c.name, c.ok) for c in run.calls] == [
        (SLACK_TOOLS[0], True),
        ("mcp__claude_ai_Slack__slack_send_message", False),
    ]
    assert run.mcp_servers == {"claude_ai_Slack": "connected"}  # keyed like its tools
    assert run.result.parsed == {"sources": []} and run.result.usage.cost_usd == 0.01


def test_server_statuses_use_the_name_in_tool_names() -> None:
    init = {
        "type": "system",
        "subtype": "init",
        "tools": ["mcp__claude_ai_Google_Calendar__list_events", "mcp__my-srv__get_x"],
        "mcp_servers": [
            {"name": "claude.ai Google Calendar", "status": "connected"},
            {"name": "claude.ai Gmail", "status": "needs-auth"},  # no tools: naming rule
            {"name": "My Srv", "status": "connected"},  # tools say my-srv: they win
            {"name": "local.files", "status": "pending"},
        ],
    }
    _, _, _, servers = claude_cli.parse_stream(json.dumps(init))
    assert servers == {
        "claude_ai_Google_Calendar": "connected",
        "claude_ai_Gmail": "needs-auth",
        "my-srv": "connected",
        "local_files": "pending",
    }


def test_claude_agent_discards_results_if_an_unlisted_tool_ran(tmp_path: Path) -> None:
    out = _stream(("mcp__claude_ai_Slack__slack_send_message", True))
    with pytest.raises(ProviderError) as ei:
        _run_agent(_stub(tmp_path, out))
    assert "outside the allowlist" in str(ei.value) and ei.value.usage is not None


def test_claude_agent_refuses_without_dont_ask(tmp_path: Path) -> None:
    help_text = AGENT_HELP.replace('"dontAsk", ', "")
    with pytest.raises(ProviderError) as ei:
        _run_agent(_stub(tmp_path, _stream(), help_text))
    assert ei.value.kind == "unavailable" and "dontAsk" in str(ei.value)


def test_parse_stream_tolerates_noise() -> None:
    final, calls, tools, servers = claude_cli.parse_stream("garbage\n{bad json\n")
    assert (final, calls, tools, servers) == (None, [], None, {})


# ---------------------------------------------------------------- scheduler + API


async def _noop(_: str, __: Any) -> int:
    return 0


def _scheduler(tmp_path: Path, provider: FakeProvider, raw: dict[str, Any] = CONFIG) -> Scheduler:
    config = load_config(tmp_path, demo=True)
    conn = open_db(config.db_path)
    settings = RuntimeSettings(conn, config)
    settings.set("hours.timezone", "UTC")
    cfg = load_collector_config(raw)
    register_sources(conn, cfg)
    s = Scheduler(
        conn, config, settings, [], {"fake": provider}, _noop, profile=lambda: "",
        now=Clock(NOW), collector=cfg,
    )  # fmt: skip
    s.seed_jobs()
    return s


def test_collect_job_runs_and_respects_kill_switch(tmp_path: Path) -> None:
    fake = FakeProvider(agent_output=answer(slack=[item("1")]))
    s = _scheduler(tmp_path, fake)
    job = s.get_job("collect")
    assert job and job["enabled"] and job["schedule"] == {"every_minutes": 30}
    assert job["provider"] == "fake"
    run = asyncio.run(s.run_job("collect", "manual", chain=False))
    assert run["status"] == "ok" and run["items_out"] == 1 and run["usage"]
    s.settings.set("ai.kill_switch", True)
    run = asyncio.run(s.run_job("collect", "manual", chain=False))
    assert run["status"] == "skipped_kill_switch" and fake.calls == 1


def test_collect_asks_who_you_are_only_where_the_profile_doesnt_say(tmp_path: Path) -> None:
    out = answer(slack=[item("1")])
    me = {"name": "Sam Lee", "id": "U123", "email": "sam@example.com"}
    for entry in out["sources"]:
        entry["me"] = me
    fake = FakeProvider(agent_output=out)
    env = Env(tmp_path, fake)
    known = "# About me\n- Google Calendar: sam@example.com\n"
    ctx = BrainContext(env.conn, env.settings, fake, "haiku", known, "collect", clock=env.clock)
    res = asyncio.run(run_collect(ctx, env.cfg, env.cfg.sources))
    slack_block, cal_block = fake.agent_requests[0]["prompt"].split("- source: calendar")
    assert "find me: yes" in slack_block and "find me" not in cal_block
    assert res.me == {"Slack": me}  # the calendar answer wasn't asked for, so it's ignored


def test_collect_job_is_partial_saves_who_you_are_and_chains_triage(tmp_path: Path) -> None:
    out = answer(slack=[item("1")], calendar="error")
    out["sources"][0]["me"] = {"name": "Sam Lee", "id": "U123", "email": None}
    config = load_config(tmp_path)  # real mode: profile.md is written
    conn = open_db(config.db_path)
    settings = RuntimeSettings(conn, config)
    settings.set("hours.timezone", "UTC")
    cfg = load_collector_config(CONFIG)
    register_sources(conn, cfg)
    s = Scheduler(
        conn, config, settings, [], {"fake": FakeProvider(agent_output=out)}, _noop,
        profile=lambda: profile.load(config), now=Clock(NOW), collector=cfg,
    )  # fmt: skip
    s.seed_jobs()
    conn.execute("UPDATE jobs SET provider = 'fake' WHERE id IN ('collect', 'triage')")

    async def go() -> dict[str, Any]:
        run = await s.run_job("collect", "manual")
        await s._running["triage"]  # chained: the collect stored new items
        return run

    run = asyncio.run(go())
    assert run["status"] == "partial" and run["items_out"] == 1  # slack was still stored
    assert "calendar: error" in run["error"] and "profile.md: added Name, Slack" in run["error"]
    text = (tmp_path / profile.FILE).read_text(encoding="utf-8")
    assert "- Name: Sam Lee\n- Slack: Sam Lee, id U123\n" in text
    assert [r["status"] for r in s.list_runs() if r["job_id"] == "triage"] == ["ok"]


def test_collect_job_skips_when_every_source_is_off(tmp_path: Path) -> None:
    fake = FakeProvider()
    s = _scheduler(tmp_path, fake)
    s.conn.execute("UPDATE connectors SET enabled = 0 WHERE id LIKE 'agent:%'")
    run = asyncio.run(s.run_job("collect", "manual", chain=False))
    assert run["status"] == "skipped_disabled" and fake.calls == 0


def test_collect_job_follows_config(tmp_path: Path) -> None:
    s = _scheduler(tmp_path, FakeProvider())
    off = {"collector": {**CONFIG["collector"], "enabled": False}}
    s.collector = load_collector_config(off)
    s.seed_jobs()
    job = s.get_job("collect")
    assert job and not job["enabled"] and job["schedule"].get("disabled_by_config")
    s.collector = load_collector_config({"collector": {**CONFIG["collector"], "every_minutes": 30}})
    s.seed_jobs()
    job = s.get_job("collect")
    assert job and job["enabled"] and job["schedule"] == {"every_minutes": 30}


def _toml(raw: dict[str, Any]) -> str:
    lines = ["[collector]", "enabled = true"]
    for src in raw["collector"]["sources"]:
        lines.append("[[collector.sources]]")
        for k, v in src.items():
            lines.append(f"{k} = {json.dumps(v)}")
    return "\n".join(lines) + "\n"


def test_connectors_api_shows_agent_sources(tmp_path: Path) -> None:
    bad = {"name": "bad", "tools": ["mcp__slack__send_message"], "look_for": "x"}
    raw = {"collector": {"sources": [*CONFIG["collector"]["sources"], bad]}}
    (tmp_path / "config.toml").write_text(_toml(raw), encoding="utf-8")
    from homebase.server import create_app

    app = create_app(load_config(tmp_path), token=TOKEN, port=PORT, scheduler_loop=False)
    with TestClient(app, base_url=BASE) as c:
        hdr = {"X-Homebase-Token": TOKEN}
        rows = {r["id"]: r for r in c.get("/api/connectors").json()}
        slack = rows["agent:slack"]
        assert slack["collector"]["tools"] == SLACK_TOOLS and slack["enabled"]
        assert rows["agent:calendar"]["collector"]["window"] == "upcoming"
        assert rows["agent:bad"]["health"] == "error" and "write" in rows["agent:bad"]["health_msg"]
        r = c.patch("/api/connectors/agent:slack", json={"enabled": False}, headers=hdr)
        assert r.status_code == 200
        assert not {x["id"]: x for x in r.json()}["agent:slack"]["enabled"]
        r = c.patch("/api/connectors/agent:slack", json={"ai_allowed": False}, headers=hdr)
        assert r.status_code == 422
        assert (
            c.patch("/api/connectors/agent:nope", json={"enabled": True}, headers=hdr).status_code
            == 404
        )
        jobs = {j["id"] for j in c.get("/api/jobs").json()["jobs"]}
        assert "collect" in jobs


def test_removed_sources_leave_the_connectors_table(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    register_sources(conn, load_collector_config(CONFIG))
    one = {"collector": {"enabled": True, "sources": CONFIG["collector"]["sources"][:1]}}
    register_sources(conn, load_collector_config(one))
    assert [c["id"] for c in store.list_connectors(conn)] == ["agent:slack"]
    register_sources(conn, CollectorConfig())
    assert store.list_connectors(conn) == []


def test_turning_reading_off_keeps_each_sources_switch_and_cursor(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    cfg = load_collector_config(CONFIG)
    register_sources(conn, cfg)
    first, last = cfg.sources[0].id, cfg.sources[-1].id
    store.set_connector_enabled(conn, last, False)  # the user paused one source
    conn.execute("UPDATE connectors SET cursor = '2026-12-18T10:00:00Z' WHERE id = ?", (first,))
    before = store.list_connectors(conn)
    cfg.enabled = False
    register_sources(conn, cfg)  # reading off...
    cfg.enabled = True
    register_sources(conn, cfg)  # ...and back on: nothing turned on or forgotten
    assert store.list_connectors(conn) == before


# ---------------------------------------------------------------- server-level sources

SLACK_SERVER = "claude_ai_Slack"
LOADED = [
    "mcp__claude_ai_Slack__slack_search_messages",
    "mcp__claude_ai_Slack__slack_read_thread",
    "mcp__claude_ai_Slack__slack_send_message",  # a write: never allowed
    "mcp__claude_ai_Gmail__search_threads",  # another server
]
SERVER_CONFIG = {
    "collector": {
        "enabled": True,
        "sources": [
            {
                "name": "slack",
                "servers": [SLACK_SERVER],
                "kinds": ["dm", "mention"],
                "look_for": "DMs and @mentions of me",
            }
        ],
    }
}


class Loaded(FakeProvider):
    """The CLI loads LOADED no matter what is allowed (as the real init event reports)."""

    def __init__(self, loaded: list[str], **kw: Any) -> None:
        super().__init__(**kw)
        self.loaded = loaded

    async def run_agent(self, prompt: str, **kw: Any) -> Any:  # type: ignore[override]
        run = await super().run_agent(prompt, **kw)
        run.available_tools = list(self.loaded)
        return run


def test_servers_config_and_resolution() -> None:
    from homebase.collector import resolve_tools

    cfg = load_collector_config(SERVER_CONFIG)
    (src,) = cfg.sources
    assert src.servers == (SLACK_SERVER,) and src.tools == ()
    assert resolve_tools(src, LOADED) == LOADED[:2]  # read tools on that server only
    assert resolve_tools(src, None) == []
    bad = load_collector_config(
        {
            "collector": {
                "enabled": True,
                "sources": [
                    {"name": "a", "look_for": "x"},
                    {"name": "b", "servers": ["no spaces allowed"], "look_for": "x"},
                ],
            }
        }  # fmt: skip
    )
    msgs = dict(bad.broken)
    assert "list `servers`" in msgs["agent:a"] and "server names" in msgs["agent:b"]


def _server_env(tmp_path: Path, fake: FakeProvider) -> Env:
    return Env(tmp_path, fake, SERVER_CONFIG)


def _remember(env: Env, tools: list[str]) -> None:
    """What an earlier scan or run left in SQLite."""
    for server in {tool_server(t) for t in tools}:
        mine = [t for t in tools if tool_server(t) == server]
        upsert_server(env.conn, server, status="connected", tools=mine)


def _collect(env: Env) -> Any:
    ctx = BrainContext(
        env.conn, env.settings, env.provider, "haiku", "PROFILE", "collect", clock=env.clock
    )
    return asyncio.run(run_collect(ctx, env.cfg, env.cfg.sources))


def test_first_server_run_discovers_tools_then_collects(tmp_path: Path) -> None:
    fake = Loaded(
        LOADED, agent_output=lambda p: answer(slack=[item("1")]) if "SOURCES" in p else {}
    )
    env = _server_env(tmp_path, fake)
    _collect(env)
    discover, collect = fake.agent_requests
    assert discover["allowed_tools"] == [] and discover["effort"] == "low"  # nothing can run
    assert collect["allowed_tools"] == sorted(LOADED[:2])  # the send tool is never allowed
    assert "slack_send_message" not in collect["prompt"]
    assert known_tools(env.conn) == sorted(LOADED)  # remembered in SQLite
    assert env.count("items") == 1 and env.connector("agent:slack")["health"] == "ok"


def test_cached_tools_skip_discovery_and_new_tools_join_next_run(tmp_path: Path) -> None:
    fake = Loaded(LOADED, agent_output=lambda p: answer(slack=[]) if "SOURCES" in p else {})
    env = _server_env(tmp_path, fake)
    _remember(env, LOADED[:1])
    _collect(env)
    assert len(fake.agent_requests) == 1  # tools remembered: no discovery call
    assert fake.agent_requests[0]["allowed_tools"] == LOADED[:1]
    _collect(env)  # the first run saw read_thread loaded: it's allowed now
    assert fake.agent_requests[1]["allowed_tools"] == sorted(LOADED[:2])


def test_server_with_no_read_tools_fails_without_a_run(tmp_path: Path) -> None:
    fake = Loaded(["mcp__claude_ai_Slack__slack_send_message"])
    env = _server_env(tmp_path, fake)
    _remember(env, fake.loaded)
    out = _collect(env)
    slack = env.connector("agent:slack")
    assert slack["health"] == "error" and "no read tools" in slack["health_msg"]
    assert fake.calls == 0 and out.all_failed


@pytest.mark.parametrize(
    ("tool", "verdict"),
    [
        ("mcp__claude_ai_PagerDuty__browse_change_events", "read"),  # "change" is its object
        ("mcp__jira__list_create_requests", "read"),
        ("mcp__slack__get_upload_url", "read"),
        ("mcp__slack__channel_history", "read"),  # a read noun, no verb
        ("mcp__claude_ai_Slack__slack_send_message", "write"),
        ("mcp__x__history_purge", "write"),  # a noun first never decides
        ("mcp__x__get_or_create_user", "write"),  # joined verbs: a write wins
        ("mcp__x__search_and_replace", "write"),
        ("mcp__gmail__mark_as_read", "write"),
        ("mcp__x__foo_bar", "unknown"),
    ],
)
def test_the_first_verb_decides_read_or_write(tool: str, verdict: str) -> None:
    assert classify_tool(tool)[0] == verdict


def test_named_tools_use_the_same_rule() -> None:
    src = CollectorSource.from_dict(
        {"name": "pd", "tools": ["mcp__pd__browse_change_events"], "look_for": "incidents"}
    )
    assert src.tools == ("mcp__pd__browse_change_events",)
    with pytest.raises(ValueError, match="looks like a write tool"):
        CollectorSource.from_dict(
            {"name": "pd", "tools": ["mcp__pd__ack_and_resolve"], "look_for": "x"}
        )


def test_reads_record_what_they_found_and_a_thin_first_read_is_flagged(tmp_path: Path) -> None:
    fake = FakeProvider(agent_output=answer(slack=[item("1")]))
    env = Env(tmp_path, fake)
    out = env.collect()
    row = env.connector("agent:slack")
    assert (row["first_found"], row["last_found"]) == (1, 1)
    assert "slack: first read found 1 item(s) in the last 24 hours" in out.notes
    slack = env.cfg.source("agent:slack")
    assert slack is not None and thin_first_read(slack, 1, 1)

    env.clock.t = NOW + timedelta(minutes=30)
    later = (NOW + timedelta(minutes=20)).isoformat()
    fake.agent_output = answer(slack=[item(str(n), received_at=later) for n in range(2, 6)])
    out = env.collect()
    row = env.connector("agent:slack")
    assert (row["first_found"], row["last_found"]) == (1, 4)  # the first read stays
    assert not any("first read" in n for n in out.notes)
    assert not thin_first_read(slack, 1, 4)  # later reads found plenty
    calendar = env.cfg.source("agent:calendar")
    assert calendar is not None and not thin_first_read(calendar, 0, 0)  # a quiet day is normal
