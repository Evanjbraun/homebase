"""Agent collector: one tool-using model run pulls new items from the user's own MCP tools
(claude.ai connectors or local MCP servers), then decides which ones need action.

This is the one place Homebase lets a model call tools. The guardrails:

- Only tools named in config.toml. A tool whose name looks like a write (send, post,
  create, delete, ...) is refused when the config loads, before any run.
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
from typing import Any

from pydantic import ValidationError

from . import store
from .brain.annotate import Judgment, suggest_tasks, write_annotation
from .brain.cheap import CHEAP_MODEL
from .brain.context import BrainContext, load_prompt
from .brain.providers.base import AgentRun, ProviderError
from .brain.rules import RULES_PROVIDER, judge
from .brain.schemas import COLLECT_SCHEMA, ITEM_KINDS, CollectedItem, CollectResult
from .connectors.base import ConnectorHealth, HealthState, RawItem
from .db import utcnow
from .hours import local_now

PREFIX = "agent:"
MAX_LOOKBACK = timedelta(hours=24)
OVERLAP = timedelta(minutes=5)
UPCOMING = timedelta(hours=24)
DEFAULT_EVERY_MINUTES = 15
MIN_EVERY_MINUTES = 5
DEFAULT_MAX_ITEMS = 40
DEFAULT_MAX_USD = 1.0
WINDOWS = ("new", "upcoming")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_TOOL_RE = re.compile(r"^mcp__[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+$")
_SERVER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
TOOLS_CACHE = "collector_tools.json"
DISCOVER_PROMPT = "Reply with the single word: ok"
DISCOVER_SYSTEM = "You are checking which tools are available. Do not call any tool."
DISCOVER_MAX_USD = 0.25  # tool names the CLI last loaded, in the data dir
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
    "push", "save",
})
# fmt: on


def write_word(tool: str) -> str | None:
    """The write verb in a tool's name, or None. The name is all we can see before a run."""
    name = tool.split("__", 2)[-1]
    return next((w for w in (m.lower() for m in _WORD_RE.findall(name)) if w in WRITE_WORDS), None)


def tool_server(tool: str) -> str:
    """mcp__claude_ai_Slack__search -> claude_ai_Slack"""
    parts = tool.split("__", 2)
    return parts[1] if len(parts) == 3 else ""


def resolve_tools(source: CollectorSource, known: list[str] | None) -> list[str]:
    """The source's allowlist: its exact tools, plus every read tool the CLI last loaded
    from its servers. Code decides what is allowed; Haiku decides what to call."""
    out = list(source.tools)
    for t in known or []:
        ok = _TOOL_RE.match(t) and tool_server(t) in source.servers and not write_word(t)
        if ok and t not in out:
            out.append(t)
    return out


def load_tool_cache(path: Path | None) -> list[str] | None:
    if path is None or not path.exists():
        return None
    try:
        tools = json.loads(path.read_text(encoding="utf-8")).get("tools")
    except (ValueError, OSError):
        return None
    return [str(t) for t in tools] if isinstance(tools, list) else None


def save_tool_cache(path: Path | None, run: AgentRun) -> None:
    if path is None or run.available_tools is None:
        return
    data = {
        "updated_at": utcnow(),
        "tools": sorted(t for t in run.available_tools if t.startswith("mcp__")),
        "servers": run.mcp_servers,
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


@dataclass(frozen=True)
class CollectorSource:
    name: str
    tools: tuple[str, ...]  # exact tool names
    look_for: str
    kinds: tuple[str, ...] = tuple(ITEM_KINDS)
    window: str = "new"
    servers: tuple[str, ...] = ()  # every read tool on these servers; Haiku picks which to call

    @property
    def id(self) -> str:
        return PREFIX + self.name

    @classmethod
    def from_dict(cls, d: Any) -> CollectorSource:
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
            if verb := write_word(t):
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
        )


@dataclass
class CollectorConfig:
    enabled: bool = False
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
    cfg = CollectorConfig(enabled=bool(section.get("enabled", False)))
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
        )
    return "\n".join(blocks)


def build_prompt(
    profile: str,
    sources: list[CollectorSource],
    windows: dict[str, Window],
    now: datetime,
    tz: str,
    allow: dict[str, list[str]] | None = None,
) -> str:
    local = local_now(now, tz).strftime("%A %Y-%m-%d %H:%M %Z").strip()
    return (
        f"PROFILE (written by the user):\n{profile}\n\n"
        f"Now: {_iso(now)} ({local} local).\n\n"
        f"SOURCES ({len(sources)}):\n{render_sources(sources, windows, tz, allow)}"
    )


# ---------------------------------------------------------------- run


@dataclass
class CollectOutcome:
    items_in: int = 0
    changed_ids: list[int] = field(default_factory=list)
    task_ids: list[int] = field(default_factory=list)
    health: dict[str, ConnectorHealth] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    tools_called: int = 0

    @property
    def all_failed(self) -> bool:
        return bool(self.health) and all(h.state != "ok" for h in self.health.values())


async def run_collect(
    ctx: BrainContext,
    cfg: CollectorConfig,
    sources: list[CollectorSource],
    *,
    mcp_config: Path | None = None,
    tools_cache: Path | None = None,
) -> CollectOutcome:
    out = CollectOutcome()
    if not sources:
        return out
    run_agent = getattr(ctx.provider, "run_agent", None)
    if run_agent is None:
        raise ProviderError(
            "unavailable", f"{ctx.provider.id} can't run the collector (it needs claude_cli)"
        )
    mcp = str(mcp_config) if mcp_config and mcp_config.exists() else None
    known = load_tool_cache(tools_cache)
    if known is None and any(s.servers for s in sources):
        # First run with server-level sources: learn the tool names (no tools allowed).
        found = await _discover(run_agent, ctx, mcp)
        save_tool_cache(tools_cache, found)
        known = found.available_tools
    allow = {s.name: resolve_tools(s, known) for s in sources}
    for s in [s for s in sources if not allow[s.name]]:
        servers = ", ".join(s.servers) or "-"
        msg = f"no read tools found on server(s) {servers}; run `homebase tools` to see them"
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
    try:
        run: AgentRun = await run_agent(
            build_prompt(ctx.profile, sources, windows, now, tz, allow),
            system=system,
            schema=COLLECT_SCHEMA,
            model=ctx.model,
            effort=ctx.effort,
            timeout_s=ctx.timeout_s,
            allowed_tools=tools,
            mcp_config=mcp,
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
    save_tool_cache(tools_cache, run)  # new tools on a server are allowed from the next run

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
                    msg = f"tools not available: {', '.join(gone)}. {msg}"
                state: HealthState = "needs_auth" if entry.status == "needs_auth" else "error"
                _fail(ctx.conn, out, src, ConnectorHealth(state, msg[:300]))
                continue
            _store_source(ctx, src, entry.items, windows[src.name], now, now_s, cfg, out)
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


async def _discover(run_agent: Any, ctx: BrainContext, mcp: str | None) -> AgentRun:
    try:
        run: AgentRun = await run_agent(
            DISCOVER_PROMPT,
            system=DISCOVER_SYSTEM,
            schema=None,
            model=ctx.model,
            effort="low",
            timeout_s=ctx.timeout_s,
            allowed_tools=[],
            mcp_config=mcp,
            max_usd=DISCOVER_MAX_USD,
        )
    except ProviderError as exc:
        if exc.usage is not None:
            ctx.record(exc.usage, ctx.model)
        raise
    ctx.record(run.result.usage, run.result.model)
    return run


def _missing_tools(run: AgentRun, wanted: list[str]) -> set[str]:
    if run.available_tools is None:
        return set()  # the CLI didn't say; trust the agent's own status
    have = set(run.available_tools)
    return {t for t in wanted if t not in have}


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
    store.record_health(conn, src.id, health, synced=True)
    conn.execute("UPDATE connectors SET cursor = ? WHERE id = ?", (_iso(now), src.id))
    out.health[src.id] = health


def _safe_url(url: str | None) -> str | None:
    u = (url or "").strip()
    return u[:2000] if u.startswith(("https://", "http://")) else None


# ---------------------------------------------------------------- registration


def register_sources(conn: sqlite3.Connection, cfg: CollectorConfig) -> None:
    """Mirror the configured sources into the connectors table (health, cursor, on/off).

    Rows for sources no longer in config.toml are removed; their items stay.
    """
    keep = [s.id for s in cfg.sources] if cfg.enabled else []
    keep += [cid for cid, _ in cfg.broken] if cfg.enabled else []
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


async def discover_tools(provider: Any, mcp_config: Path | None) -> AgentRun:
    """One tiny run with no tools allowed, to read which MCP tools the CLI loads."""
    return await provider.run_agent(  # type: ignore[no-any-return]
        DISCOVER_PROMPT,
        system=DISCOVER_SYSTEM,
        schema=None,
        model=CHEAP_MODEL["claude_cli"],
        effort="low",
        timeout_s=180,
        allowed_tools=[],
        mcp_config=str(mcp_config) if mcp_config else None,
        max_usd=DISCOVER_MAX_USD,
    )
