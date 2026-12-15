"""The honest scan: wait for servers, merge tools the model sees, and report every server
that isn't usable, with exit codes. Fixtures only."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from homebase.brain.providers.base import AgentRun, ProviderError, ProviderResult, Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.collector import known_tools, list_servers, upsert_server
from homebase.db import open_db
from homebase.mcp_config import FoundServer, Prepared
from homebase.scan import build_report, merge_listed, report_lines, scan

SLACK = "mcp__claude_ai_Slack__slack_search_messages"
GMAIL = "mcp__claude_ai_Gmail__search_threads"


def _run(tools: list[str], servers: dict[str, str], listed: list[Any] | None = None) -> AgentRun:
    return AgentRun(
        ProviderResult("", {"tools": listed or []}, Usage(), "m"),
        available_tools=tools,
        mcp_servers=servers,
    )


def test_tools_the_model_sees_fill_in_servers_that_connected_late() -> None:
    run = _run(
        [SLACK],
        {"claude_ai_Slack": "connected", "claude_ai_Gmail": "pending"},
        [GMAIL, "mcp__made_up_server__x", "not a tool", 7],
    )
    merge_listed(run)
    assert run.available_tools == sorted([SLACK, GMAIL])  # unknown server: dropped
    assert run.mcp_servers["claude_ai_Gmail"] == "connected"


def test_report_lists_every_server_that_isnt_ready() -> None:
    run = _run(
        [SLACK, "mcp__claude_ai_Slack__slack_send_message"],
        {
            "claude_ai_Slack": "connected",
            "claude_ai_Gmail": "pending",
            "claude_ai_Jira": "needs-auth",
            "local": "failed",
            "empty": "connected",
        },
    )
    run.mcp_errors = ["bad: missing command"]
    found = [
        FoundServer("user:github", "github", "Claude Code (user)", "~/.claude.json", {}),
        FoundServer("user:local", "local", "Claude Code (user)", "~/.claude.json", {}),
    ]
    mcp = Prepared(missing={"linear": ["HB_LINEAR_TOKEN"]})
    report = build_report(run, mcp, {"local"}, found, wait_s=30)
    by = {s.name: s for s in report.servers}
    assert by["claude_ai_Slack"].ready and by["claude_ai_Slack"].counts()["write"] == 1
    assert "30s" in (by["claude_ai_Gmail"].note or "")
    assert "claude.ai → Settings → Connectors" in (by["claude_ai_Jira"].note or "")
    assert by["local"].origin == "Homebase mcp.json"
    assert "${HB_LINEAR_TOKEN}" in (by["linear"].note or "")
    assert by["empty"].note == "empty is connected but loaded no tools."
    assert [f.name for f in report.hidden] == ["github"]  # local is visible: not hidden
    assert report.config_errors == ["bad: missing command"]
    assert report.exit_code == 2  # some tools, some servers not ready
    public = report.public()
    slack = next(x for x in public["servers"] if x["name"] == "claude_ai_Slack")
    assert sorted(t["verdict"] for t in slack["tools"]) == ["read", "write"]


def test_signed_out_and_turned_off_servers_are_not_failures() -> None:
    servers = {"claude_ai_Slack": "connected", "claude_ai_Gmail": "needs-auth",
               "claude_ai_Google_Drive": "needs-auth", "claude_ai_Asana": "disabled"}  # fmt: skip
    report = build_report(_run([SLACK], servers), Prepared(), set(), [])
    assert report.exit_code == 0 and report.not_ready == []
    assert [s.name for s in report.off] == [
        "claude_ai_Asana",
        "claude_ai_Gmail",
        "claude_ai_Google_Drive",
    ]
    text = "\n".join(report_lines(report))
    assert "2 not signed in (not counted)" in text and "Gmail" not in text  # a count
    assert "1 turned off in Claude (not counted)" in text
    assert "https://claude.ai/settings/connectors" in text and "`--all` lists them" in text
    text = "\n".join(report_lines(report, show_all=True))
    assert "Not signed in (not counted): Gmail, Google Drive" in text
    assert "Turned off in Claude (not counted): Asana" in text
    assert "claude_ai_Gmail" not in text  # one summary line, not a row per connector


def test_mcp_json_names_match_by_tool_prefix() -> None:
    run = _run(["mcp__my_files__list_files"], {"my_files": "connected"})
    found = [FoundServer("user:my.files", "my.files", "Claude Code (user)", "~/.claude.json", {})]
    mcp = Prepared(missing={"team notes": ["HB_TEAM_NOTES_TOKEN"]})
    report = build_report(run, mcp, {"my.files", "team notes"}, found)
    by = {s.name: s for s in report.servers}
    assert by["my_files"].origin == "Homebase mcp.json" and "team_notes" in by
    assert report.hidden == []  # visible under its tool prefix


def test_exit_codes() -> None:
    ok = build_report(_run([SLACK], {"claude_ai_Slack": "connected"}), Prepared(), set(), [])
    assert ok.exit_code == 0
    none = build_report(_run([], {"claude_ai_Slack": "pending"}), Prepared(), set(), [])
    assert none.exit_code == 1  # no MCP tools loaded: non-zero
    failed = build_report(None, Prepared(), set(), [], error="failed: boom")
    assert failed.exit_code == 1


def test_migration_clears_rows_saved_under_display_names(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    upsert_server(conn, "claude.ai Gmail", status="connected")  # the duplicate
    upsert_server(conn, "claude_ai_Gmail", status="connected", tools=[GMAIL])
    upsert_server(conn, "my-srv", status="connected")
    sql = Path(__file__).parent.parent / "homebase" / "migrations" / "008_server_names.sql"
    conn.executescript(sql.read_text(encoding="utf-8"))
    assert [s["name"] for s in list_servers(conn)] == ["claude_ai_Gmail", "my-srv"]


class Discovering(FakeProvider):
    def __init__(self, run: AgentRun | Exception) -> None:
        super().__init__()
        self.run_ = run
        self.kw: dict[str, Any] = {}

    async def run_agent(self, prompt: str, **kw: Any) -> Any:  # type: ignore[override]
        self.kw = kw
        if isinstance(self.run_, Exception):
            raise self.run_
        return self.run_


def test_scan_waits_for_servers_allows_no_tools_and_remembers(tmp_path: Path) -> None:
    run = _run([SLACK], {"claude_ai_Slack": "connected", "claude_ai_Gmail": "pending"}, [GMAIL])
    provider = Discovering(run)
    conn = open_db(tmp_path / "t.db")
    report, got = asyncio.run(scan(provider, tmp_path, conn, wait_s=45, found=[]))
    assert got is run and report.exit_code == 0
    assert provider.kw["allowed_tools"] == [] and provider.kw["effort"] == "low"
    assert provider.kw["env"]["MCP_CONNECTION_NONBLOCKING"] == "false"
    assert provider.kw["env"]["MCP_CONNECT_TIMEOUT_MS"] == "45000"
    assert provider.kw["schema"]["required"] == ["tools"]
    assert known_tools(conn) == sorted([SLACK, GMAIL])  # kept in SQLite
    by = {x["name"]: x for x in list_servers(conn)}
    assert by["claude_ai_Gmail"]["status"] == "connected"
    assert by["claude_ai_Slack"]["origin"] == "claude.ai connector"


def test_scan_failure_is_reported_not_raised(tmp_path: Path) -> None:
    provider = Discovering(ProviderError("unavailable", "`claude` not found on PATH"))
    report, run = asyncio.run(scan(provider, tmp_path, found=[]))
    assert run is None and report.exit_code == 1 and "not found" in (report.error or "")
    (tmp_path / "mcp.json").write_text("{not json")
    report, _ = asyncio.run(scan(provider, tmp_path, found=[]))
    assert "isn't valid JSON" in (report.error or "")
