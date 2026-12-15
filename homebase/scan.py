"""Honest MCP scan: which servers the agent collector can reach, the tools each one loads,
and why any others can't be used yet. `homebase tools`, Setup, and the Connectors page
all use it, and what it finds is kept in SQLite (mcp_servers) for the Connectors page.

The claude CLI reports its MCP servers in its first event, and a server still connecting
shows there as `pending`, with none of its tools. So every agent run asks the CLI to wait
for servers (MCP_CONNECTION_NONBLOCKING=false and the startup waits, see ClaudeCLI), and
the scan also asks the model to list the `mcp__` tools it actually has: a server that
connected after the first event still counts. Only names on servers the CLI reported are
kept, so a made-up name can't add a server, and the allowlist is still enforced by the
CLI (`--allowedTools`) and checked against the transcript.

Servers kept in your own Claude settings (Claude Code user/local scope, Claude Desktop)
are hidden from the collector, which runs isolated from those settings. The scan lists
them so they're never silently missing; Setup can import them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import mcp_config
from .brain.cheap import CHEAP_MODEL
from .brain.providers.base import AgentRun, ProviderError
from .brain.providers.claude_cli import MCP_WAIT_S, mcp_wait_env, tool_prefix
from .collector import (
    _TOOL_RE,
    classify_tool,
    group_by_server,
    note_for,
    pretty_server,
    remember_run,
    server_origin,
    server_statuses,
    tool_counts,
    tool_server,
    upsert_server,
)
from .mcp_config import FILE as MCP_FILE
from .mcp_config import FoundServer, Prepared, load, prepare

WAIT_S = MCP_WAIT_S
DISCOVER_MAX_USD = 0.25
MARK = {"connected": "✓", "pending": "…", "missing-env": "!"}
# Not signed in, or turned off in Claude: the user's choice. Listed, never a failure.
OFF = {"needs-auth": "Not signed in", "disabled": "Turned off in Claude"}
DISCOVER_SYSTEM = (
    "You are checking which tools are available to you. Do not call any tool. "
    "Return the exact name of every tool you have whose name starts with mcp__, in the "
    "`tools` array. Copy each name exactly as you see it; never guess or invent a name."
)
DISCOVER_PROMPT = "List every tool you have whose name starts with mcp__."
DISCOVER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"tools": {"type": "array", "items": {"type": "string"}}},
    "required": ["tools"],
    "additionalProperties": False,
}


async def discover(
    provider: Any,
    mcp: Prepared,
    *,
    model: str | None = None,
    wait_s: float = WAIT_S,
    timeout_s: float = 240,
) -> AgentRun:
    """One small run with no tools allowed. Returns what the CLI loaded, with tools the
    model sees merged in (see the module docstring)."""
    run: AgentRun = await provider.run_agent(
        DISCOVER_PROMPT,
        system=DISCOVER_SYSTEM,
        schema=DISCOVER_SCHEMA,
        model=model or CHEAP_MODEL["claude_cli"],
        effort="low",
        timeout_s=timeout_s,
        allowed_tools=[],
        mcp_config=mcp.path,
        mcp_servers=mcp.servers,
        max_usd=DISCOVER_MAX_USD,
        env=mcp_wait_env(wait_s),
    )
    merge_listed(run)
    return run


def merge_listed(run: AgentRun) -> None:
    parsed = run.result.parsed
    listed = parsed.get("tools") if isinstance(parsed, dict) else None
    if not isinstance(listed, list) or run.available_tools is None:
        return
    have = set(run.available_tools)
    servers = set(run.mcp_servers) or {tool_server(t) for t in have if t.startswith("mcp__")}
    for t in listed:
        if not isinstance(t, str) or not _TOOL_RE.match(t) or tool_server(t) not in servers:
            continue
        have.add(t)
        if run.mcp_servers.get(tool_server(t)) == "pending":
            run.mcp_servers[tool_server(t)] = "connected"  # connected after the first event
    run.available_tools = sorted(have)


# ---------------------------------------------------------------- report


@dataclass
class ServerReport:
    name: str
    status: str  # connected | pending | needs-auth | failed | disabled | missing-env
    origin: str
    tools: list[str] = field(default_factory=list)
    note: str | None = None

    @property
    def ready(self) -> bool:
        return self.status == "connected"

    def counts(self) -> dict[str, int]:
        return tool_counts(self.tools)

    def public(self) -> dict[str, Any]:
        tools = []
        for t in self.tools:
            verdict, word = classify_tool(t)
            tools.append({"name": t, "verdict": verdict, "word": word})
        return {
            "name": self.name,
            "status": self.status,
            "origin": self.origin,
            "note": self.note,
            "tools": tools,
            "counts": self.counts(),
        }


@dataclass
class ScanReport:
    servers: list[ServerReport] = field(default_factory=list)
    hidden: list[FoundServer] = field(default_factory=list)  # set up for Claude, not visible
    config_errors: list[str] = field(default_factory=list)
    error: str | None = None  # the scan itself couldn't run
    wait_s: float = WAIT_S

    @property
    def tools(self) -> list[str]:
        return sorted(t for s in self.servers for t in s.tools)

    @property
    def not_ready(self) -> list[ServerReport]:
        """Servers that should work but don't: still connecting, failed, missing a secret."""
        return [s for s in self.servers if not s.ready and s.status not in OFF]

    @property
    def off(self) -> list[ServerReport]:
        return [s for s in self.servers if s.status in OFF]

    @property
    def exit_code(self) -> int:
        """0: every server that should work is connected (signed-out and turned-off ones
        don't count). 1: no MCP tools loaded (or the scan failed). 2: some tools loaded,
        but a server that should work doesn't, or mcp.json has a bad entry."""
        if self.error or not self.tools:
            return 1
        return 2 if self.not_ready or self.config_errors else 0

    def public(self) -> dict[str, Any]:
        return {
            "servers": [s.public() for s in self.servers],
            "hidden": [f.public() for f in self.hidden],
            "config_errors": self.config_errors,
            "error": self.error,
            "exit_code": self.exit_code,
            "wait_s": self.wait_s,
        }


def build_report(
    run: AgentRun | None,
    mcp: Prepared,
    homebase: set[str],
    found: list[FoundServer],
    *,
    wait_s: float = WAIT_S,
    error: str | None = None,
) -> ScanReport:
    report = ScanReport(wait_s=wait_s, error=error)
    by_server: dict[str, set[str]] = {}
    statuses: dict[str, str] = {}
    if run is not None:
        by_server = group_by_server(run.available_tools or [])
        statuses = server_statuses(run, by_server)
        report.config_errors = list(run.mcp_errors)
    for name in sorted(statuses):
        status = statuses[name]
        note: str | None = None
        if status == "connected" and not by_server.get(name):
            note = f"{name} is connected but loaded no tools."
        elif status != "connected":
            note = note_for(status, name, wait_s)
        tools = sorted(by_server.get(name, set()))
        origin = server_origin(name, homebase)
        report.servers.append(ServerReport(name, status, origin, tools, note))
    for name, missing in sorted(mcp.missing.items()):
        key = tool_prefix(name)
        note = note_for("missing-env", key, wait_s, missing)
        report.servers.append(ServerReport(key, "missing-env", "Homebase mcp.json", note=note))
    visible = set(statuses) | {tool_prefix(n) for n in homebase}
    report.hidden = [f for f in found if tool_prefix(f.name) not in visible]
    return report


def store_report(conn: sqlite3.Connection, report: ScanReport) -> None:
    """Keep what the scan saw, for the Connectors page and the next runs."""
    for s in report.servers:
        tools = s.tools if s.status == "connected" else (s.tools or None)  # None: keep old
        upsert_server(conn, s.name, status=s.status, tools=tools, origin=s.origin, note=s.note)


async def scan(
    provider: Any,
    data_dir: Path,
    conn: sqlite3.Connection | None = None,
    *,
    model: str | None = None,
    wait_s: float = WAIT_S,
    found: list[FoundServer] | None = None,
) -> tuple[ScanReport, AgentRun | None]:
    """Run the scan, remember what it found (SQLite, when `conn` is given), and report."""
    path = data_dir / MCP_FILE
    try:
        homebase = set(load(path))
        mcp = prepare(path)
    except ValueError as exc:
        return ScanReport(error=f"{path} isn't valid JSON: {exc}", wait_s=wait_s), None
    found = mcp_config.find_servers() if found is None else found
    try:
        run = await discover(provider, mcp, model=model, wait_s=wait_s)
    except ProviderError as exc:
        report = build_report(None, mcp, homebase, found, wait_s=wait_s, error=f"{exc.kind}: {exc}")
        return report, None
    report = build_report(run, mcp, homebase, found, wait_s=wait_s)
    if conn is not None:
        remember_run(conn, run, homebase)
        store_report(conn, report)
    return report, run


# ---------------------------------------------------------------- text (terminal)


SIGN_IN_URL = "https://claude.ai/settings/connectors"


def off_label(status: str) -> str:
    """A status mid-sentence: "not signed in", "turned off in Claude"."""
    label = OFF.get(status, status)
    return label[0].lower() + label[1:]


def report_lines(report: ScanReport, show_all: bool = False) -> list[str]:
    """Human-readable scan report: `homebase tools` and `homebase setup`. Signed-out and
    turned-off connectors are only counted unless show_all: most people have dozens."""
    lines: list[str] = []
    if report.error:
        lines.append(f"! The scan couldn't run: {report.error}")
    if report.servers:
        lines.append("MCP servers the collector can see:")
    for s in report.servers:
        if s.status in OFF:
            continue  # summed up below, one line per kind
        c = s.counts()
        what = f"{len(s.tools)} tools ({c['read']} read)" if s.tools else s.status
        lines.append(f"  {MARK.get(s.status, '✗')} {s.name:<34} {what:<24} {s.origin}")
        if s.note:
            lines.append(f"      {s.note}")
    for e in report.config_errors:
        lines.append(f"  ✗ mcp.json entry skipped by the CLI: {e}")
    for status, label in OFF.items():
        names = [pretty_server(s.name) for s in report.off if s.status == status]
        if names and show_all:
            lines.append(f"  - {label} (not counted): {', '.join(names)}")
        elif names:
            lines.append(f"  - {len(names)} {off_label(status)} (not counted)")
    if any(s.status == "needs-auth" for s in report.off):
        lines.append(
            f"    To use one, sign in at {SIGN_IN_URL} and scan again."
            + ("" if show_all else " `--all` lists them.")
        )
    if report.hidden:
        lines += [
            "",
            "Hidden: set up in your own Claude settings, which the collector doesn't load:",
        ]
        lines += [f"  - {f.name:<34} {f.scope}" for f in report.hidden]
        lines.append("  Import the ones you want in Setup (secrets stay out of files).")
    return lines


TOOL_LABEL = {
    "read": ("read   ", ""),
    "write": ("refused", "  ({word})"),
    "unknown": ("unknown", "  (not a recognized read name: used only if you list it in tools)"),
}


def tool_lines(report: ScanReport) -> list[str]:
    lines = ["", "Tools by server. Turning a server on gives the agent its read tools."]
    for s in report.servers:
        if not s.tools:
            continue
        lines.append(f"\n  {s.name}")
        for t in s.tools:
            verdict, word = classify_tool(t)
            label, why = TOOL_LABEL[verdict]
            lines.append(f"    {label}  {t}{why.format(word=word)}")
    return lines
