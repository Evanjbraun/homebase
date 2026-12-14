"""Collector hardening from user testing: read tools by allowlist (not a write blacklist),
pending servers never empty an allowlist, ${VAR} references in mcp.json, first run right
away, and one-source test runs. Fixtures only."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from homebase.brain.context import BrainContext
from homebase.brain.providers.base import AgentRun, ProviderResult, ToolCall, Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.collector import (
    _missing_tools as missing_tools,
)
from homebase.collector import (
    classify_tool,
    import_tool_cache,
    known_tools,
    list_servers,
    load_collector_config,
    mark_stale,
    remember_run,
    resolve_tools,
    upsert_server,
)
from homebase.db import open_db

from .test_collector import (
    NOW,
    SERVER_CONFIG,
    Env,
    Loaded,
    _run_agent,
    _scheduler,
    _stream,
    _stub,
    answer,
    item,
)

SLACK = "claude_ai_Slack"


@pytest.mark.parametrize(
    ("tool", "verdict"),
    [
        ("mcp__claude_ai_Slack__slack_schedule_message", "write"),  # the reported gap
        ("mcp__claude_ai_Slack__slack_search_messages", "read"),
        ("mcp__slack__conversations_history", "read"),
        ("mcp__jira__getIssue", "read"),
        ("mcp__claude_ai_Gmail__authenticate", "write"),
        ("mcp__claude_ai_Gmail__complete_authentication", "write"),
        ("mcp__x__get_or_create_channel", "write"),  # a write word always wins
        ("mcp__x__dm_user", "unknown"),  # unfamiliar: never assumed to be a read
        ("mcp__x__conversations_open", "unknown"),
    ],
)
def test_classify_tool(tool: str, verdict: str) -> None:
    assert classify_tool(tool)[0] == verdict


def test_server_sources_take_only_recognized_reads_but_named_tools_are_vouched() -> None:
    known = [
        f"mcp__{SLACK}__slack_search_messages",
        f"mcp__{SLACK}__slack_schedule_message",
        f"mcp__{SLACK}__dm_user",
    ]
    (src,) = load_collector_config(SERVER_CONFIG).sources
    assert resolve_tools(src, known) == [f"mcp__{SLACK}__slack_search_messages"]
    raw = {
        "collector": {
            "enabled": True,
            "sources": [
                {
                    "name": "s",
                    "servers": [SLACK],
                    "tools": [f"mcp__{SLACK}__dm_user"],
                    "look_for": "x",
                },
                {"name": "w", "tools": [f"mcp__{SLACK}__slack_schedule_message"], "look_for": "x"},
            ],
        }
    }
    cfg = load_collector_config(raw)
    assert resolve_tools(cfg.sources[0], known) == [
        f"mcp__{SLACK}__dm_user",  # you named it: you vouched for it
        f"mcp__{SLACK}__slack_search_messages",
    ]
    assert "schedule" in dict(cfg.broken)["agent:w"]  # a named write is still refused


def _run(
    tools: list[str], servers: dict[str, str], calls: list[ToolCall] | None = None
) -> AgentRun:
    return AgentRun(
        ProviderResult("", {}, Usage(), "m"),
        calls=calls or [],
        available_tools=tools,
        mcp_servers=servers,
    )


def test_a_pending_server_keeps_its_remembered_tools(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    a, b = f"mcp__{SLACK}__search", f"mcp__{SLACK}__read_thread"
    gmail = "mcp__claude_ai_Gmail__search_threads"
    both = {SLACK: "connected", "claude_ai_Gmail": "connected"}
    remember_run(conn, _run([a, b, gmail], both))
    # Slack is still connecting when the CLI reports: its tools are missing from the list.
    remember_run(conn, _run([gmail], {SLACK: "pending", "claude_ai_Gmail": "connected"}))
    assert known_tools(conn) == sorted([a, b, gmail])
    slack = next(x for x in list_servers(conn) if x["name"] == SLACK)
    assert slack["status"] == "pending" and "didn't finish connecting" in slack["note"]
    # A tool that ran counts as loaded; a connected server's list replaces the old one.
    ran = ToolCall(a, ok=True)
    remember_run(conn, _run([gmail], {SLACK: "pending", "claude_ai_Gmail": "connected"}, [ran]))
    assert a in (known_tools(conn) or [])
    remember_run(conn, _run([a], both))
    assert known_tools(conn) == [a]  # gone from a connected server: gone
    mark_stale(conn)  # mcp.json changed
    assert known_tools(conn) is None  # look again on the next run
    assert all(x["stale"] for x in list_servers(conn))


def test_old_tool_cache_file_moves_into_sqlite(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    old = tmp_path / "collector_tools.json"
    old.write_text(
        json.dumps({"tools": [f"mcp__{SLACK}__search"], "servers": {SLACK: "connected"}})
    )
    assert import_tool_cache(conn, old) and not old.exists()
    assert known_tools(conn) == [f"mcp__{SLACK}__search"]
    assert not import_tool_cache(conn, old)


def test_pending_servers_are_not_counted_as_missing_tools() -> None:
    a = f"mcp__{SLACK}__search"
    run = _run([], {SLACK: "pending"})
    assert missing_tools(run, [a]) == set()
    assert missing_tools(_run([], {SLACK: "needs-auth"}), [a]) == {a}
    assert missing_tools(_run([], {SLACK: "needs-auth"}, [ToolCall(a, ok=True)]), [a]) == set()


# ---------------------------------------------------------------- ${VAR} references


def _mcp(tmp_path: Path, servers: dict[str, Any]) -> Path:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return path


LOCAL_CONFIG = {
    "collector": {
        "enabled": True,
        "sources": [
            {"name": "local", "servers": ["local"], "kinds": ["ticket"], "look_for": "my tickets"}
        ],
    }
}


def _collect(env: Env, mcp: Path) -> Any:
    from homebase.collector import run_collect

    ctx = BrainContext(
        env.conn, env.settings, env.provider, "haiku", "P", "collect", clock=env.clock
    )
    return asyncio.run(run_collect(ctx, env.cfg, env.cfg.sources, mcp_config=mcp))


def test_unresolved_reference_fails_the_source_without_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HB_LOCAL_TOKEN", raising=False)
    monkeypatch.setattr("homebase.mcp_config.get_secret", lambda _: None)
    mcp = _mcp(tmp_path, {"local": {"command": "srv", "env": {"TOKEN": "${HB_LOCAL_TOKEN}"}}})
    fake = FakeProvider()
    env = Env(tmp_path, fake, LOCAL_CONFIG)
    upsert_server(env.conn, "local", status="connected", tools=["mcp__local__list_issues"])
    out = _collect(env, mcp)
    row = env.connector("agent:local")
    assert row["health"] == "error" and "${HB_LOCAL_TOKEN}" in row["health_msg"]
    assert fake.calls == 0 and out.all_failed


def test_references_resolve_from_the_keyring_into_the_run_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HB_LOCAL_TOKEN", raising=False)
    monkeypatch.setattr(
        "homebase.mcp_config.get_secret", lambda k: "s3cret" if k == "mcp:HB_LOCAL_TOKEN" else None
    )
    mcp = _mcp(tmp_path, {"local": {"command": "srv", "env": {"TOKEN": "${HB_LOCAL_TOKEN}"}}})
    fake = Loaded(["mcp__local__list_issues"], agent_output=answer())
    env = Env(tmp_path, fake, LOCAL_CONFIG)
    upsert_server(env.conn, "local", status="connected", tools=["mcp__local__list_issues"])
    _collect(env, mcp)
    (req,) = fake.agent_requests
    assert req["mcp_config"] is None  # not the file with references...
    assert req["mcp_servers"]["local"]["env"]["TOKEN"] == "s3cret"  # ...the resolved servers
    assert "s3cret" not in mcp.read_text()  # and the file on disk never holds it


def test_cli_gets_resolved_servers_in_its_private_run_folder(tmp_path: Path) -> None:
    servers = {"local": {"command": "srv", "env": {"TOKEN": "s3cret"}}}
    binary = _stub(tmp_path, _stream())
    _run_agent(binary, mcp_servers=servers)
    rec = json.loads((tmp_path / "argv.json").read_text())
    path = rec["argv"][rec["argv"].index("--mcp-config") + 1]
    # resolve(): on macOS the temp dir is /var/... but the child sees /private/var/...
    assert Path(path).parent.resolve() == Path(rec["cwd"]).resolve()
    assert Path(path).name == "homebase-mcp.json"
    assert json.loads(rec["mcp"]) == {"mcpServers": servers}
    assert not Path(path).exists()  # removed with the run folder
    assert rec["nonblocking"] == "false"  # every agent run waits for MCP servers


def test_init_errors_are_reported() -> None:
    from homebase.brain.providers.claude_cli import init_errors

    line = json.dumps(
        {
            "type": "system",
            "subtype": "init",
            "mcp_server_errors": [{"name": "bad", "error": "missing command"}, "oops"],
        }
    )
    assert init_errors("noise\n" + line) == ["bad: missing command", "oops"]


# ---------------------------------------------------------------- scheduling


def test_first_collect_runs_right_away_and_test_runs_leave_the_schedule(tmp_path: Path) -> None:
    fake = FakeProvider(agent_output=answer(slack=[item("1")]))
    s = _scheduler(tmp_path, fake)
    job = s.get_job("collect")
    assert job and job["next_run_at"].startswith(
        NOW.strftime("%Y-%m-%dT%H:%M")
    )  # not a full interval later
    run = asyncio.run(s.run_job("collect", "manual", chain=False, only=["agent:slack"]))
    assert run["status"] == "ok"
    assert "SOURCES (1)" in fake.agent_requests[0]["prompt"]  # just the one source
    after = s.get_job("collect")
    assert after and after["next_run_at"] == job["next_run_at"]  # schedule untouched


def test_reloaded_sources_run_soon(tmp_path: Path) -> None:
    s = _scheduler(tmp_path, FakeProvider())
    s.conn.execute("UPDATE jobs SET next_run_at = '2099-01-01T00:00:00Z', last_run_at = 'x'")
    cfg = load_collector_config(
        {
            "collector": {
                **SERVER_CONFIG["collector"],
                "sources": [{**SERVER_CONFIG["collector"]["sources"][0], "look_for": "changed"}],
            }
        }
    )
    changed = s.set_collector(cfg)
    assert changed == ["agent:slack"]
    job = s.get_job("collect")
    assert job and job["next_run_at"].startswith("2026-12-14")
