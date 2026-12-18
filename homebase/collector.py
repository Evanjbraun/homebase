"""Agent collector: one tool-using model run pulls new items from the user's own MCP tools
(claude.ai connectors or local MCP servers), then decides which ones need action.

It is on by default: turn a Claude connector on (Setup or the Connectors page) and it's
read; no app registrations. Sources come from the database (the UI) and from
[[collector.sources]] in config.toml (by hand).

This is the one place Homebase lets a model call tools. The guardrails:

- Only read tools: a tool found on a server must have a read word in its name and no
  write word; a tool named in a source is refused if its name has a write word.
- The CLI runs with no built-in tools, `--permission-mode dontAsk`, an explicit
  `--allowedTools` list, and no user/project settings (see ClaudeCLI.run_agent).
- The transcript is audited: if an MCP tool outside the list ran, nothing is stored.
- The answer is data only: validated against COLLECT_SCHEMA and stored like any
  connector's items. Action items become *suggested* tasks; nothing is sent.

Windows: each source keeps its own cursor, the start time of its last successful run.
A "new" source is asked for items since cursor - 5 min (overlap; stored items dedupe by
id), never further back than 24 hours, so the first run looks back 24 hours. An
"upcoming" source (a calendar) is always asked for the next 24 hours.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from . import profile, store
from .brain.annotate import Judgment, suggest_tasks, write_annotation
from .brain.context import BrainContext, load_prompt
from .brain.providers.base import AgentRun, ProviderError
from .brain.providers.claude_cli import MCP_WAIT_S, tool_prefix
from .brain.rules import RULES_PROVIDER, judge
from .brain.schemas import COLLECT_SCHEMA, ITEM_KINDS, CollectedItem, CollectResult
from .connectors.base import ConnectorHealth, HealthState, RawItem
from .db import utcnow
from .hours import local_now
from .mcp_config import prepare, refs, server_names

PREFIX = "agent:"
MAX_LOOKBACK = timedelta(hours=24)
OVERLAP = timedelta(minutes=5)
UPCOMING = timedelta(hours=24)
DEFAULT_EVERY_MINUTES = 30
MIN_EVERY_MINUTES = 5
DEFAULT_MAX_ITEMS = 40
DEFAULT_MAX_USD = 1.0
WINDOWS = ("new", "upcoming")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_TOOL_RE = re.compile(r"^mcp__[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+$")
_SERVER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
TOOLS_CACHE = "collector_tools.json"  # before 0.2: tool memory lived in this file
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# Verbs that mean a tool changes something. Matched against whole words of the tool's
# own name (slack_send_message -> send), so nouns like "messages" or "pinned" don't trip it.
# fmt: off
WRITE_WORDS = frozenset({
    "send", "post", "create", "update", "delete", "remove", "write", "edit", "modify", "patch",
    "put", "insert", "reply", "forward", "draft", "archive", "move", "mark", "add", "set",
    "invite", "reschedule", "cancel", "accept", "decline", "rsvp", "react", "upload", "share",
    "assign", "close", "merge", "comment", "publish", "approve", "reject", "trash", "rename",
    "join", "leave", "pin", "unpin", "star", "subscribe", "unsubscribe", "submit", "execute",
    "deploy", "kick", "ban", "mute", "transition", "resolve", "reopen", "revoke", "grant",
    "push", "save", "schedule", "snooze", "remind", "start", "stop", "run", "trigger",
    "invoke", "call", "exec", "eval", "enable", "disable", "restore", "revert", "rollback",
    "apply", "import", "transfer", "pay", "book", "sign", "lock", "unlock", "clear", "reset",
    "purge", "drop", "kill", "restart", "notify", "request", "complete", "finish", "follow",
    "unfollow", "like", "unlike", "vote", "bookmark", "dismiss", "acknowledge", "change",
    "replace", "append", "prepend", "attach", "detach", "link", "unlink", "store", "record",
    "install", "uninstall", "configure", "fork", "copy", "duplicate", "block", "unblock",
    "flag", "unflag", "categorize", "respond", "answer", "confirm", "authenticate",
    "authorize", "login", "logout", "connect", "disconnect",
})
# Words that say a tool only reads. A tool Homebase picks up on its own (a server-level
# source) must have one of these and no write word: an unfamiliar name is never assumed
# to be a read. To use one anyway, name it in the source's `tools`.
READ_WORDS = frozenset({
    "get", "list", "search", "read", "fetch", "find", "query", "view", "show", "describe",
    "lookup", "look", "retrieve", "count", "browse", "preview", "inspect", "history", "info",
    "details",
})
# fmt: on
Verdict = Literal["read", "write", "unknown"]


def _words(tool: str) -> list[str]:
    return [m.lower() for m in _WORD_RE.findall(tool.split("__", 2)[-1])]


def write_word(tool: str) -> str | None:
    """The write verb in a tool's name, or None. The name is all we can see before a run."""
    return next((w for w in _words(tool) if w in WRITE_WORDS), None)


# Read words that are nouns, not verbs: they never decide ahead of a write verb.
READ_NOUNS = frozenset({"history", "info", "details"})
# Words that join two verbs (get_or_create): then any write word wins.
JOINERS = frozenset({"and", "or", "then"})


def classify_tool(tool: str) -> tuple[Verdict, str | None]:
    """The first verb decides, since later words are its object: list_create_requests
    reads, history_purge writes. Joined verbs (get_or_create) write if either does. With
    no verb, a read noun (channel_history) reads; anything else is ("unknown", None)."""
    words = _words(tool)
    if JOINERS & set(words) and (verb := write_word(tool)):
        return "write", verb
    for w in words:
        if w in WRITE_WORDS:
            return "write", w
        if w in READ_WORDS and w not in READ_NOUNS:
            return "read", w
    noun = next((w for w in words if w in READ_NOUNS), None)
    return ("read", noun) if noun else ("unknown", None)


def tool_counts(tools: list[str]) -> dict[str, int]:
    """{"read": n, "write": n, "unknown": n}"""
    out = {"read": 0, "write": 0, "unknown": 0}
    for t in tools:
        out[classify_tool(t)[0]] += 1
    return out


def group_by_server(tools: list[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for t in tools:
        if t.startswith("mcp__"):
            out.setdefault(tool_server(t), set()).add(t)
    return out


def server_statuses(run: AgentRun, grouped: dict[str, set[str]]) -> dict[str, str]:
    """The CLI's server statuses; a server it listed tools for but no status (an older
    CLI that lists tools, not servers) counts as connected."""
    return {**{name: "connected" for name in grouped}, **run.mcp_servers}


def tool_server(tool: str) -> str:
    """mcp__claude_ai_Slack__search -> claude_ai_Slack"""
    parts = tool.split("__", 2)
    return parts[1] if len(parts) == 3 else ""


def resolve_tools(source: CollectorSource, known: list[str] | None) -> list[str]:
    """The source's allowlist: its exact tools, plus every tool the CLI last loaded from
    its servers whose name says it only reads. Code decides what is allowed; Haiku
    decides what to call."""
    out = list(source.tools)
    for t in known or []:
        ok = _TOOL_RE.match(t) and tool_server(t) in source.servers
        if ok and classify_tool(t)[0] == "read" and t not in out:
            out.append(t)
    return out


# ---------------------------------------------------------------- MCP servers (SQLite)

CONNECTOR_PREFIX = "claude_ai_"
NOT_READY_HELP = {
    "pending": "didn't finish connecting within {wait}s. Scan again, or wait longer (--wait 60).",
    "needs-auth": "isn't signed in. {signin}",
    "failed": "failed to start or connect. Check its command or URL, or `claude mcp list`.",
    "disabled": "is disabled in your Claude settings.",
    "missing-env": "needs {vars}: set it in Homebase's environment, or import the server "
    "again with secrets in the OS keyring (Setup).",
}


def server_origin(name: str, homebase: set[str]) -> str:
    """`name` is a tool prefix; `homebase` holds mcp.json's names as written."""
    if name in {tool_prefix(h) for h in homebase}:
        return "Homebase mcp.json"
    if name.startswith(CONNECTOR_PREFIX):
        return "claude.ai connector"
    return "Claude"


def note_for(
    status: str, name: str, wait_s: float = MCP_WAIT_S, missing: list[str] | None = None
) -> str:
    signin = (
        "To use it, connect it in claude.ai → Settings → Connectors."
        if name.startswith(CONNECTOR_PREFIX)
        else "Run `claude`, then `/mcp`, and sign in to it."
    )
    tmpl = NOT_READY_HELP.get(status, "isn't usable ({status}).")
    vars_ = refs(missing or [])
    return f"{pretty_server(name)} " + tmpl.format(
        wait=int(wait_s), signin=signin, vars=vars_, status=status
    )


def pretty_server(name: str) -> str:
    """claude_ai_Google_Calendar -> Google Calendar"""
    return name.removeprefix(CONNECTOR_PREFIX).replace("_", " ").strip() or name


def me_label(src: CollectorSource) -> str:
    """The connector a source reads, as profile.md's Me section names it: "Slack"."""
    server = src.servers[0] if src.servers else tool_server(src.tools[0]) if src.tools else ""
    return pretty_server(server) if server else src.name


def known_tools(conn: sqlite3.Connection) -> list[str] | None:
    """Tool names remembered from scans and runs, or None if Homebase should look again
    (never looked, or mcp.json changed since)."""
    rows = conn.execute("SELECT tools, stale FROM mcp_servers").fetchall()
    if not rows or any(r["stale"] for r in rows):
        return None
    return sorted({str(t) for r in rows for t in json.loads(r["tools"] or "[]")})


def list_servers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM mcp_servers ORDER BY name"):
        d = dict(r)
        d["tools"] = json.loads(d["tools"] or "[]")
        d["stale"] = bool(d["stale"])
        out.append(d)
    return out


def upsert_server(
    conn: sqlite3.Connection,
    name: str,
    *,
    status: str,
    tools: list[str] | None = None,
    origin: str | None = None,
    note: str | None = None,
) -> None:
    """Record what a scan or run saw. tools=None keeps the remembered tools."""
    now = utcnow()
    conn.execute(
        "INSERT INTO mcp_servers (name, status, origin, tools, note, stale, seen_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 0, ?, ?) ON CONFLICT(name) DO UPDATE SET"
        " status = excluded.status, origin = COALESCE(excluded.origin, origin),"
        " tools = CASE WHEN ? THEN excluded.tools ELSE tools END, note = excluded.note,"
        " stale = 0, seen_at = excluded.seen_at, updated_at = excluded.updated_at",
        (name, status, origin, json.dumps(sorted(tools or [])), note, now, now, tools is not None),
    )


def remember_run(conn: sqlite3.Connection, run: AgentRun, homebase: set[str] | None = None) -> None:
    """Remember the MCP tools the CLI loaded, per server.

    A server that wasn't connected when the CLI reported (pending: it connects later, or
    on its first tool call) keeps the tools remembered from before, so a slow server
    never empties an allowlist. Tools that ran successfully count as loaded too.
    """
    if run.available_tools is None:
        return
    homebase = homebase or set()
    old = {s["name"]: set(s["tools"]) for s in list_servers(conn)}
    fresh = group_by_server(run.available_tools + [c.name for c in run.calls if c.ok])
    for name, status in server_statuses(run, fresh).items():
        if status == "connected":
            tools = fresh.get(name, set())  # a connected server lists all it has
        else:
            tools = old.get(name, set()) | fresh.get(name, set())
        upsert_server(
            conn,
            name,
            status=status,
            tools=sorted(tools),
            origin=server_origin(name, homebase),
            note=None if status == "connected" else note_for(status, name),
        )


def mark_stale(conn: sqlite3.Connection) -> None:
    """mcp.json changed: the next run looks at the tools again."""
    conn.execute("UPDATE mcp_servers SET stale = 1")


def import_tool_cache(conn: sqlite3.Connection, path: Path) -> bool:
    """One-time move of collector_tools.json (before 0.2) into SQLite."""
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not conn.execute("SELECT 1 FROM mcp_servers LIMIT 1").fetchone():
        by: dict[str, list[str]] = {}
        for t in data.get("tools") or [] if isinstance(data, dict) else []:
            by.setdefault(tool_server(str(t)), []).append(str(t))
        servers = (data.get("servers") if isinstance(data, dict) else None) or {}
        for name in set(by) | set(servers):
            upsert_server(
                conn, name, status=str(servers.get(name, "unknown")), tools=by.get(name, [])
            )
    path.unlink(missing_ok=True)
    return True


@dataclass(frozen=True)
class CollectorSource:
    name: str
    tools: tuple[str, ...]  # exact tool names
    look_for: str
    kinds: tuple[str, ...] = tuple(ITEM_KINDS)
    window: str = "new"
    servers: tuple[str, ...] = ()  # every read tool on these servers; Haiku picks which to call
    origin: str = field(default="config", compare=False)  # config (config.toml) | ui (SQLite)

    @property
    def id(self) -> str:
        return PREFIX + self.name

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "servers": list(self.servers),
            "tools": list(self.tools),
            "kinds": list(self.kinds),
            "window": self.window,
            "look_for": self.look_for,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, d: Any, origin: str = "config") -> CollectorSource:
        if not isinstance(d, dict):
            raise ValueError("each [[collector.sources]] entry must be a table")
        name = str(d.get("name") or "")
        if not _NAME_RE.match(name):
            raise ValueError("`name` must be 1-40 lowercase letters, digits, - or _")
        tools = d.get("tools") or []
        servers = d.get("servers") or []
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise ValueError(f"{name}: `tools` must be a list of MCP tool names")
        if not isinstance(servers, list) or not all(
            isinstance(x, str) and _SERVER_RE.match(x) for x in servers
        ):
            raise ValueError(f"{name}: `servers` must be a list of MCP server names")
        if not tools and not servers:
            raise ValueError(f"{name}: list `servers` (or exact `tools`) to read from")
        for t in tools:
            if not _TOOL_RE.match(t):
                raise ValueError(f"{name}: {t!r} isn't an MCP tool name (mcp__<server>__<tool>)")
            verdict, verb = classify_tool(t)
            if verdict == "write":
                raise ValueError(
                    f"{name}: {t!r} looks like a write tool ({verb!r}); only read tools are allowed"
                )
        look_for = str(d.get("look_for") or "").strip()
        if not look_for:
            raise ValueError(f"{name}: `look_for` must say what to collect")
        kinds = d.get("kinds") or ITEM_KINDS
        if not isinstance(kinds, list) or not set(kinds) <= set(ITEM_KINDS):
            raise ValueError(f"{name}: `kinds` must be a list from {', '.join(ITEM_KINDS)}")
        window = str(d.get("window") or "new")
        if window not in WINDOWS:
            raise ValueError(f"{name}: `window` must be new or upcoming")
        return cls(
            name,
            tuple(dict.fromkeys(tools)),
            look_for,
            tuple(kinds),
            window,
            tuple(dict.fromkeys(servers)),
            origin,
        )


@dataclass
class CollectorConfig:
    enabled: bool = True  # on by default: it only runs once a source is turned on
    every_minutes: int = DEFAULT_EVERY_MINUTES
    provider: str | None = None
    model: str | None = None
    max_items_per_source: int = DEFAULT_MAX_ITEMS
    max_usd_per_run: float | None = DEFAULT_MAX_USD
    sources: list[CollectorSource] = field(default_factory=list)
    # (connector id, message) for entries that couldn't be loaded: shown, never hidden.
    broken: list[tuple[str, str]] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.sources)

    def source(self, source_id: str) -> CollectorSource | None:
        return next((s for s in self.sources if s.id == source_id), None)


def load_collector_config(raw: dict[str, Any]) -> CollectorConfig:
    section = raw.get("collector")
    if section is None:
        return CollectorConfig()
    if not isinstance(section, dict):
        return CollectorConfig(broken=[(PREFIX + "config", "[collector] must be a table")])
    cfg = CollectorConfig(enabled=bool(section.get("enabled", True)))
    problems: list[str] = []

    def num(key: str, default: Any, lo: float, hi: float, kind: type) -> Any:
        v = section.get(key, default)
        if v is None and key == "max_usd_per_run":
            return None
        if isinstance(v, bool) or not isinstance(v, int | float) or not lo <= v <= hi:
            problems.append(f"[collector] {key} must be a number from {lo:g} to {hi:g}")
            return default
        return kind(v)

    cfg.every_minutes = num("every_minutes", DEFAULT_EVERY_MINUTES, MIN_EVERY_MINUTES, 1440, int)
    cfg.max_items_per_source = num("max_items_per_source", DEFAULT_MAX_ITEMS, 1, 200, int)
    cfg.max_usd_per_run = num("max_usd_per_run", DEFAULT_MAX_USD, 0.01, 100, float)
    cfg.provider = section.get("provider") or None
    cfg.model = section.get("model") or None
    entries = section.get("sources") or []
    if not isinstance(entries, list):
        problems.append("[[collector.sources]] must be a list of tables")
        entries = []
    for i, entry in enumerate(entries):
        try:
            src = CollectorSource.from_dict(entry)
        except ValueError as exc:
            name = entry.get("name") if isinstance(entry, dict) else None
            label = name if isinstance(name, str) and _NAME_RE.match(name) else f"source-{i + 1}"
            cfg.broken.append((PREFIX + label, str(exc)))
            continue
        if cfg.source(src.id):
            cfg.broken.append((src.id + "-dup", f"two sources are named {src.name!r}"))
            continue
        cfg.sources.append(src)
    if problems:
        cfg.broken.append((PREFIX + "config", "; ".join(problems)))
    return cfg


# ---------------------------------------------------------------- sources from the UI (SQLite)


def db_sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        {
            "name": r["name"],
            "servers": json.loads(r["servers"]),
            "tools": json.loads(r["tools"]),
            "kinds": json.loads(r["kinds"]),
            "window": r["time_window"],
            "look_for": r["look_for"],
        }
        for r in conn.execute("SELECT * FROM collector_sources ORDER BY created_at, name")
    ]


def save_source(conn: sqlite3.Connection, entry: dict[str, Any]) -> CollectorSource:
    """Validate and store a source (new or edited). Raises ValueError, never stores a
    write tool or a bad name."""
    src = CollectorSource.from_dict(entry, origin="ui")
    now = utcnow()
    conn.execute(
        "INSERT INTO collector_sources (name, servers, tools, kinds, time_window, look_for,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE"
        " SET servers = excluded.servers, tools = excluded.tools, kinds = excluded.kinds,"
        " time_window = excluded.time_window, look_for = excluded.look_for,"
        " updated_at = excluded.updated_at",
        (
            src.name,
            json.dumps(list(src.servers)),
            json.dumps(list(src.tools)),
            json.dumps(list(src.kinds)),
            src.window,
            src.look_for,
            now,
            now,
        ),
    )
    return src


def delete_db_source(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("DELETE FROM collector_sources WHERE name = ?", (name,)).rowcount > 0


def effective_config(
    raw: dict[str, Any], conn: sqlite3.Connection | None, enabled: bool | None = None
) -> CollectorConfig:
    """config.toml's [collector] plus the sources turned on in the UI. `enabled` is the
    on/off switch saved from the UI; None follows config.toml (default: on)."""
    cfg = load_collector_config(raw)
    if enabled is not None:
        cfg.enabled = enabled
    for i, entry in enumerate(db_sources(conn) if conn is not None else []):
        try:
            src = CollectorSource.from_dict(entry, origin="ui")
        except ValueError as exc:
            cfg.broken.append((PREFIX + str(entry.get("name") or f"ui-{i + 1}"), str(exc)))
            continue
        if cfg.source(src.id):
            msg = (
                f"{src.name!r} is defined in config.toml and in the UI; the config.toml one is used"
            )
            cfg.broken.append((src.id + "-dup", msg))
            continue
        cfg.sources.append(src)
    return cfg


# ---------------------------------------------------------------- windows + prompt


@dataclass(frozen=True)
class Window:
    since: datetime
    until: datetime


def window_for(source: CollectorSource, cursor: str | None, now: datetime) -> Window:
    if source.window == "upcoming":
        return Window(now, now + UPCOMING)
    since = now - MAX_LOOKBACK  # first run, or a cursor older than the cap
    last = parse_time(cursor)
    if last is not None:
        since = max(since, last - OVERLAP)
    return Window(since, now)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def render_sources(
    sources: list[CollectorSource],
    windows: dict[str, Window],
    tz: str,
    allow: dict[str, list[str]] | None = None,
    find_me: set[str] | None = None,
) -> str:
    blocks = []
    for s in sources:
        w = windows[s.name]
        local = local_now(w.since, tz).strftime("%Y-%m-%d %H:%M %Z").strip()
        if s.window == "upcoming":
            when = f"upcoming: events starting from {_iso(w.since)} to {_iso(w.until)}"
        else:
            when = f"new: received at or after {_iso(w.since)} ({local} local), up to now"
        blocks.append(
            f"- source: {s.name}\n  window: {when}\n"
            f"  tools: {', '.join((allow or {}).get(s.name, s.tools))}\n"
            f"  kinds: {', '.join(s.kinds)}\n  look for: {s.look_for}"
            + ("\n  find me: yes" if s.name in (find_me or set()) else "")
        )
    return "\n".join(blocks)


def build_prompt(
    profile: str,
    sources: list[CollectorSource],
    windows: dict[str, Window],
    now: datetime,
    tz: str,
    allow: dict[str, list[str]] | None = None,
    find_me: set[str] | None = None,
) -> str:
    local = local_now(now, tz).strftime("%A %Y-%m-%d %H:%M %Z").strip()
    return (
        f"PROFILE (written by the user):\n{profile}\n\n"
        f"Now: {_iso(now)} ({local} local).\n\n"
        f"SOURCES ({len(sources)}):\n{render_sources(sources, windows, tz, allow, find_me)}"
    )


# ---------------------------------------------------------------- run


def thin_first_read(src: CollectorSource, first_found: int | None, last_found: int | None) -> bool:
    return store.thin_read(src.window, first_found, last_found)


@dataclass
class CollectOutcome:
    items_in: int = 0
    changed_ids: list[int] = field(default_factory=list)
    task_ids: list[int] = field(default_factory=list)
    health: dict[str, ConnectorHealth] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    tools_called: int = 0
    me: dict[str, dict[str, str | None]] = field(default_factory=dict)  # label -> name, id, email

    @property
    def all_failed(self) -> bool:
        return bool(self.health) and all(h.state != "ok" for h in self.health.values())


async def run_collect(
    ctx: BrainContext,
    cfg: CollectorConfig,
    sources: list[CollectorSource],
    *,
    mcp_config: Path | None = None,
) -> CollectOutcome:
    out = CollectOutcome()
    if not sources:
        return out
    run_agent = getattr(ctx.provider, "run_agent", None)
    if run_agent is None:
        raise ProviderError(
            "unavailable", f"{ctx.provider.id} can't run the collector (it needs claude_cli)"
        )
    try:
        mcp = prepare(mcp_config)
    except ValueError as exc:
        for s in sources:
            _fail(ctx.conn, out, s, ConnectorHealth("error", f"mcp.json isn't valid JSON: {exc}"))
        return out
    homebase = server_names(mcp_config)
    known = known_tools(ctx.conn)
    if known is None and any(s.servers for s in sources):
        # First run with server-level sources (or mcp.json changed): learn the tool names.
        from .scan import discover

        try:
            found = await discover(ctx.provider, mcp, model=ctx.model, timeout_s=ctx.timeout_s)
        except ProviderError as exc:
            if exc.usage is not None:
                ctx.record(exc.usage, ctx.model)
            raise
        ctx.record(found.result.usage, found.result.model)
        remember_run(ctx.conn, found, homebase)
        known = known_tools(ctx.conn) or found.available_tools
    allow = {
        s.name: [t for t in resolve_tools(s, known) if tool_server(t) not in mcp.missing]
        for s in sources
    }
    for s in [s for s in sources if not allow[s.name]]:
        unset = sorted({v for x in s.servers for v in mcp.missing.get(x, [])})
        if unset:
            msg = note_for("missing-env", s.name, missing=unset)
        else:
            servers = ", ".join(s.servers) or "-"
            msg = (
                f"no read tools found on server(s) {servers}; run `homebase tools` to see"
                " what loaded and why"
            )
        _fail(ctx.conn, out, s, ConnectorHealth("error", msg))
    sources = [s for s in sources if allow[s.name]]
    if not sources:
        return out
    now = ctx.clock()
    tz = str(ctx.settings.get("hours.timezone"))
    cursors = {
        r["id"]: r["cursor"]
        for r in ctx.conn.execute(
            f"SELECT id, cursor FROM connectors WHERE id IN ({','.join('?' * len(sources))})",
            [s.id for s in sources],
        )
    }
    windows = {s.name: window_for(s, cursors.get(s.id), now) for s in sources}
    system = load_prompt("collect").replace("MAX_ITEMS", str(cfg.max_items_per_source))
    tools = sorted({t for s in sources for t in allow[s.name]})
    known_me = profile.filled(ctx.profile)
    find_me = {s.name for s in sources if me_label(s).lower() not in known_me}
    try:
        run: AgentRun = await run_agent(
            build_prompt(ctx.profile, sources, windows, now, tz, allow, find_me),
            system=system,
            schema=COLLECT_SCHEMA,
            model=ctx.model,
            effort=ctx.effort,
            timeout_s=ctx.timeout_s,
            allowed_tools=tools,
            mcp_config=mcp.path,
            mcp_servers=mcp.servers,
            max_usd=cfg.max_usd_per_run,
        )
        ctx.record(run.result.usage, run.result.model)
        try:
            result = CollectResult.model_validate(run.result.parsed)
        except ValidationError as exc:
            msg = f"collector output didn't match the schema: {exc}"[:600]
            raise ProviderError("bad_output", msg) from None
    except ProviderError as exc:
        if exc.usage is not None:
            ctx.record(exc.usage, ctx.model)
        for s in sources:  # the whole run failed, so every source did; cursors stay put
            health = ConnectorHealth("error", f"{exc.kind}: {exc}"[:300])
            store.record_health(ctx.conn, s.id, health, synced=False)
            out.health[s.id] = health
        raise
    out.tools_called = sum(1 for c in run.calls if c.name.startswith("mcp__"))
    remember_run(ctx.conn, run, homebase)  # new tools on a server are allowed from the next run

    missing_tools = _missing_tools(run, tools)
    by_name = {s.name: s for s in sources}
    seen: set[str] = set()
    now_s = utcnow()
    ctx.conn.execute("BEGIN")
    try:
        for entry in result.sources:
            src = by_name.get(entry.source)
            if src is None or src.name in seen:
                out.notes.append(f"ignored an answer for unknown source {entry.source[:40]!r}")
                continue
            seen.add(src.name)
            gone = [t for t in allow[src.name] if t in missing_tools]
            if entry.status != "ok" or len(gone) == len(allow[src.name]):
                msg = entry.message or "the agent couldn't read this source"
                if gone:
                    states = sorted(
                        {f"{tool_server(t)}: {run.mcp_servers.get(tool_server(t), 'not loaded')}"
                         for t in gone}
                    )  # fmt: skip
                    msg = f"tools not available ({'; '.join(states)}): {', '.join(gone)}. {msg}"
                state: HealthState = "needs_auth" if entry.status == "needs_auth" else "error"
                _fail(ctx.conn, out, src, ConnectorHealth(state, msg[:300]))
                continue
            _store_source(ctx, src, entry.items, windows[src.name], now, now_s, cfg, out)
            if entry.me is not None and src.name in find_me:
                out.me.setdefault(me_label(src), entry.me.model_dump())
        for src in sources:
            if src.name not in seen:
                _fail(
                    ctx.conn,
                    out,
                    src,
                    ConnectorHealth("error", "the agent returned nothing for this source"),
                )
        ctx.conn.execute("COMMIT")
    except Exception:
        ctx.conn.execute("ROLLBACK")
        raise
    return out


def _missing_tools(run: AgentRun, wanted: list[str]) -> set[str]:
    """Allowed tools the CLI didn't load. A server still connecting (pending) when the CLI
    reported isn't counted as missing: it connects on first use. A tool that ran is there."""
    if run.available_tools is None:
        return set()  # the CLI didn't say; trust the agent's own status
    have = set(run.available_tools) | {c.name for c in run.calls if c.ok}
    pending = {s for s, st in run.mcp_servers.items() if st == "pending"}
    return {t for t in wanted if t not in have and tool_server(t) not in pending}


def _fail(
    conn: sqlite3.Connection, out: CollectOutcome, src: CollectorSource, health: ConnectorHealth
) -> None:
    store.record_health(conn, src.id, health, synced=False)
    out.health[src.id] = health


def _store_source(
    ctx: BrainContext,
    src: CollectorSource,
    items: list[CollectedItem],
    w: Window,
    now: datetime,
    now_s: str,
    cfg: CollectorConfig,
    out: CollectOutcome,
) -> None:
    conn = ctx.conn
    kept: list[tuple[RawItem, CollectedItem]] = []
    dropped: dict[str, int] = {}
    ids: set[str] = set()

    def drop(why: str) -> None:
        dropped[why] = dropped.get(why, 0) + 1

    for it in items[: cfg.max_items_per_source]:
        ext = it.external_id.strip()[:200]
        when = parse_time(it.received_at)
        if it.kind not in src.kinds:
            drop(f"kind {it.kind}")
        elif when is None:
            drop("bad time")
        elif ext in ids:
            drop("duplicate")
        elif src.window == "new" and when < w.since:
            drop("older than the window")  # 24 h is the hard cap
        elif src.window == "upcoming" and not (now - timedelta(hours=1) <= when <= w.until):
            drop("outside the next 24 h")
        else:
            ids.add(ext)
            raw = RawItem(
                source=src.id,
                kind=it.kind,
                external_id=ext,
                title=it.title.strip()[:300] or "(no subject)",
                received_at=min(when, now) if src.window == "new" else when,
                body=it.body,
                author=(it.author or "").strip()[:120] or None,
                thread_id=(it.thread_id or "").strip()[:200] or None,
                url=_safe_url(it.url),
                # An event's time isn't part of the content hash; keeping it in raw makes
                # a moved meeting count as changed.
                raw={
                    "via": "collector",
                    **({"start": _iso(when)} if src.window == "upcoming" else {}),
                },
            )
            kept.append((raw, it))
    out.items_in += len(items)
    if len(items) > cfg.max_items_per_source:
        dropped["over the per-source cap"] = len(items) - cfg.max_items_per_source
    if dropped:
        out.notes.append(
            f"{src.name}: dropped " + ", ".join(f"{n} ({w})" for w, n in dropped.items())
        )

    if src.window == "new":
        # Messages don't change: the first capture wins, so a re-read in the overlap
        # (where the model may word a title differently) can't churn the item.
        existing = {
            r["external_id"]
            for r in conn.execute(
                "SELECT external_id FROM items WHERE source = ?"
                f" AND external_id IN ({','.join('?' * len(ids))})",
                (src.id, *ids),
            )
        }
        kept = [(r, it) for r, it in kept if r.external_id not in existing]
    changed = store.upsert_items(conn, [r for r, _ in kept])
    if src.window == "upcoming":  # the next 24 h is the complete set: cancelled events leave
        present = {r.external_id for r, _ in kept}
        for item_id in store.reconcile(conn, src.id, set(src.kinds), present):
            if item_id not in changed:
                changed.append(item_id)
    changed_set = set(changed)
    for raw, it in kept:
        row = conn.execute(
            "SELECT id FROM items WHERE source = ? AND external_id = ?", (src.id, raw.external_id)
        ).fetchone()
        if row is None or row["id"] not in changed_set:
            continue
        rule = judge(raw.kind, raw.title)  # certain kinds (meetings) are judged by code
        j: Judgment = rule or it
        write_annotation(
            conn,
            row["id"],
            raw.content_hash,
            j,
            provider=RULES_PROVIDER if rule else ctx.provider.id,
            model=None if rule else ctx.model,
            now=now_s,
        )
        has_task = conn.execute(
            "SELECT 1 FROM tasks WHERE item_id = ? AND origin = 'ai' LIMIT 1", (row["id"],)
        ).fetchone()
        if not has_task:  # one AI suggestion per item, even if an update rewords it
            actions = rule.action_items if rule else it.action_items
            out.task_ids.extend(suggest_tasks(conn, row["id"], actions))
    out.changed_ids.extend(i for i in changed if i not in out.changed_ids)
    health = ConnectorHealth("ok")
    first = conn.execute("SELECT first_found FROM connectors WHERE id = ?", (src.id,)).fetchone()
    if first is not None and first["first_found"] is None:
        span = "in the last 24 hours" if src.window == "new" else "in the next 24 hours"
        out.notes.append(f"{src.name}: first read found {len(items)} item(s) {span}")
    store.record_health(conn, src.id, health, synced=True)
    conn.execute(
        "UPDATE connectors SET cursor = ?, last_found = ?, first_found = COALESCE(first_found, ?)"
        " WHERE id = ?",
        (_iso(now), len(items), len(items), src.id),
    )
    out.health[src.id] = health


def _safe_url(url: str | None) -> str | None:
    u = (url or "").strip()
    return u[:2000] if u.startswith(("https://", "http://")) else None


# ---------------------------------------------------------------- registration


def register_sources(conn: sqlite3.Connection, cfg: CollectorConfig) -> None:
    """Mirror the configured sources into the connectors table (health, cursor, on/off).

    Rows for sources no longer in config.toml are removed; their items stay. Turning
    reading off keeps every source's row, so its on/off and cursor are there when it's back.
    """
    keep = [s.id for s in cfg.sources] + [cid for cid, _ in cfg.broken]
    marks = ",".join("?" * len(keep))
    conn.execute(
        "DELETE FROM connectors WHERE id LIKE 'agent:%'"
        + (f" AND id NOT IN ({marks})" if keep else ""),
        keep,
    )
    if not cfg.enabled:
        return
    for s in cfg.sources:
        store.ensure_connector(conn, s.id, enabled=True)
        old = conn.execute("SELECT config FROM connectors WHERE id = ?", (s.id,)).fetchone()
        if json.loads(old["config"] or "{}").get("broken"):  # config fixed: clear its error
            store.record_health(conn, s.id, ConnectorHealth("unknown"), synced=False)
        meta = {
            "collector": True,
            "kinds": list(s.kinds),
            "window": s.window,
            "tools": list(s.tools),
            "servers": list(s.servers),
        }
        conn.execute("UPDATE connectors SET config = ? WHERE id = ?", (json.dumps(meta), s.id))
    for cid, msg in cfg.broken:
        store.ensure_connector(conn, cid, enabled=True)
        meta = {"collector": True, "broken": True, "kinds": [], "tools": []}
        conn.execute("UPDATE connectors SET config = ? WHERE id = ?", (json.dumps(meta), cid))
        store.record_health(conn, cid, ConnectorHealth("error", msg), synced=False)
