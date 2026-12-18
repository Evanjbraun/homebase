"""FastAPI app: auth middleware, REST routes, WebSocket endpoint, static shell."""

from __future__ import annotations

import asyncio
import html
import logging
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, accounts, agent_brief, handoff, mcp_config, service, store, tasks
from . import profile as profile_md
from . import setup as setup_logic
from .agents import console_io, focus
from .agents.pty_session import TerminalManager, cleanup_orphans
from .agents.service import AgentService
from .analytics.collector import record_usage
from .analytics.report import batch_fill_rate, events_csv, report
from .analytics.rollup import local_date
from .analytics.service import AnalyticsService
from .brain.digest import latest_digest
from .brain.providers.base import Provider
from .brain.providers.claude_cli import ClaudeCLI, clean_stale_run_dirs
from .brain.providers.codex_cli import CodexCLI
from .brain.providers.fake import FakeProvider
from .brain.schemas import ITEM_KINDS
from .collector import PREFIX as COLLECTOR_PREFIX
from .collector import (
    TOOLS_CACHE,
    CollectorConfig,
    delete_db_source,
    effective_config,
    import_tool_cache,
    list_servers,
    mark_stale,
    pretty_server,
    register_sources,
    save_source,
    thin_first_read,
    tool_counts,
)
from .connectors.base import Connector, ConnectorError, ConnectorHealth, FetchResult
from .connectors.demo import DemoConnector
from .connectors.github import PAT_SECRET, GitHubConnector, normalize_host
from .connectors.gmail import CLIENT_SECRET as GMAIL_CLIENT_SECRET
from .connectors.gmail import GmailAuth, GmailConnector
from .connectors.mcp_generic import McpConnector, McpSourceConfig
from .connectors.msgraph import GUID_RE, MAIL_SCOPES, SCOPES, MsalAuth, MsGraphConnector
from .connectors.rss import RssConnector, feeds_from_config
from .connectors.slack import TOKEN_SECRET as SLACK_SECRET
from .connectors.slack import SlackConnector
from .db import open_db, utcnow
from .keystore import delete_secret, get_secret, set_secret
from .news import Fetcher, NewsService
from .scan import scan as run_scan
from .scheduler import Scheduler
from .security import TOKEN_HEADER, host_ok, origin_ok, token_ok
from .settings import (
    SOURCE_TO_CONNECTOR,
    Config,
    RuntimeSettings,
    default_data_dir,
    github_host,
)
from .ws import Hub

log = logging.getLogger("homebase.server")
STATIC_DIR = Path(__file__).resolve().parent / "static"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
WATCH_INTERVAL_S = 2.0
CONFIG_FILE = "config.toml"
BRIEF_EVERY = timedelta(hours=24)
DEMO_TRIAGE_MAX_BATCHES = 10
DEFAULT_SLACK_ANNOUNCE = ["#announcements"]
# Connectors that authenticate with a token the user pastes in (stored in the OS keyring).
TOKEN_SECRETS = {"github": PAT_SECRET, "slack": SLACK_SECRET}


class SnoozeBody(BaseModel):
    until: datetime


class TaskBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    due: date | None = None
    item_id: int | None = None


class JobPatch(BaseModel):
    enabled: bool | None = None
    provider: str | None = None  # "" resets to the default provider
    model: str | None = None  # "" resets to the CLI's default model


def build_connectors(config: Config) -> list[Connector]:
    if config.demo:
        return [DemoConnector()]
    cfg = config.raw.get("connectors", {})
    gh, slack, ms = cfg.get("github", {}), cfg.get("slack", {}), cfg.get("msgraph", {})
    rss = cfg.get("rss", {}) if isinstance(cfg.get("rss"), dict) else {}
    gmail = cfg.get("gmail", {})
    try:
        github: Connector = GitHubConnector(
            use_gh_cli=gh.get("use_gh_cli", True),
            include_notifications=gh.get("notifications", True),
            host=normalize_host(gh.get("host")),
        )
    except ValueError as exc:
        github = BrokenConnector("github", f"[connectors.github] host: {exc}")
    return [
        *mcp_connectors(config, cfg.get("mcp", [])),
        RssConnector(feeds_from_config(rss), enabled=bool(rss.get("enabled", False))),
        github,
        GmailConnector(GmailAuth(gmail.get("client_id", ""))),
        SlackConnector(
            announcement_channels=slack.get("announcement_channels", DEFAULT_SLACK_ANNOUNCE)
        ),
        MsGraphConnector(
            MsalAuth(
                ms.get("client_id", ""),
                ms.get("tenant", ""),
                config.data_dir / "msgraph_cache.bin",
                email_only=ms.get("email_only", False),
            ),
            announcement_senders=ms.get("announcement_senders", []),
            focused_only=ms.get("focused_only", False),
            unread_only=ms.get("unread_only", False),
            email_only=ms.get("email_only", False),
        ),
    ]


class BrokenConnector:
    """A config entry that couldn't be loaded: shown on the Connectors page, never hidden."""

    kinds: set[str] = set()

    def __init__(self, connector_id: str, message: str) -> None:
        self.id = connector_id
        self.message = message
        self.default_enabled = True

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth("error", self.message)

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        raise ConnectorError(ConnectorHealth("error", self.message))


def mcp_connectors(config: Config, entries: Any) -> list[Connector]:
    out: list[Connector] = []
    if not isinstance(entries, list):
        return [BrokenConnector("mcp", "[[connectors.mcp]] must be a list of tables")]
    for i, entry in enumerate(entries):
        try:
            mcfg = McpSourceConfig.from_dict(entry)
        except (ValueError, TypeError, AttributeError) as exc:
            name = entry.get("name") if isinstance(entry, dict) else None
            out.append(BrokenConnector(f"mcp:{name or i + 1}", str(exc)))
            continue
        SOURCE_TO_CONNECTOR[mcfg.name] = f"mcp:{mcfg.name}"  # per-connector "AI allowed"
        out.append(McpConnector(mcfg, config.data_dir))
    return out


def connector_enabled_default(config: Config, connector_id: str) -> bool:
    """Demo is always on. Real connectors start off unless config.toml enables them."""
    if config.demo:
        return True
    return bool(config.raw.get("connectors", {}).get(connector_id, {}).get("enabled", False))


class ConnectorPatch(BaseModel):
    enabled: bool | None = None
    ai_allowed: bool | None = None


class HandoffBody(BaseModel):
    item_id: int
    folder: str | None = Field(default=None, min_length=1, max_length=1024)


class LaunchBody(BaseModel):
    provider: str = Field(pattern="^(claude_code|codex)$")
    cwd: str = Field(min_length=1, max_length=1024)
    resume: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,128}$")


class GraphAppBody(BaseModel):
    client_id: str
    tenant: str = ""
    email_only: bool = False


class TokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=400)


class SourceBody(BaseModel):
    servers: list[str] = Field(default_factory=list, max_length=20)
    tools: list[str] = Field(default_factory=list, max_length=100)
    kinds: list[str] = Field(default_factory=list, max_length=len(ITEM_KINDS))
    window: str = Field(default="new", pattern="^(new|upcoming)$")
    look_for: str = Field(min_length=1, max_length=1000)


class CollectorPatch(BaseModel):
    enabled: bool | None = None


class ServerToggle(BaseModel):
    on: bool


class NotesBody(BaseModel):
    notes: str = Field(max_length=4000)


class LinksBody(BaseModel):
    claude: bool | None = None
    codex: bool | None = None


class ImportBody(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=50)
    mode: str = Field(default="keyring", pattern="^(keyring|env)$")


class HostBody(BaseModel):
    host: str = Field(min_length=1, max_length=255)


class GmailAppBody(BaseModel):
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str | None = Field(default=None, min_length=1, max_length=300)


@dataclass
class Live:
    """What a config reload swaps in."""

    collector: CollectorConfig
    config_error: str | None = None
    config_stamp: tuple[int, int] | None = None  # config.toml as last read
    mcp_stamp: tuple[int, int] | None = None  # mcp.json as last seen
    brief_at: datetime | None = None
    brief_error: str | None = None


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _connector_section(raw_connectors: dict[str, Any], cid: str) -> Any:
    if cid.startswith("mcp:"):
        entries = raw_connectors.get("mcp")
        name = cid[4:]
        return next(
            (e for e in entries or [] if isinstance(e, dict) and str(e.get("name")) == name),
            entries if not isinstance(entries, list) else None,
        )
    return raw_connectors.get(cid)


def build_providers() -> dict[str, Provider]:
    return {"fake": FakeProvider(), "claude_cli": ClaudeCLI(), "codex_cli": CodexCLI()}


def create_app(
    config: Config,
    *,
    token: str,
    port: int,
    providers: dict[str, Provider] | None = None,
    connectors: list[Connector] | None = None,
    scheduler_loop: bool = True,
    terminal_manager: TerminalManager | None = None,
    news_fetcher: Fetcher | None = None,
    run_mode: str = "terminal",  # terminal | service (started at login)
) -> FastAPI:
    conn = open_db(config.db_path)
    if not config.demo:
        import_tool_cache(conn, config.data_dir / TOOLS_CACHE)  # before 0.2: a JSON file
    connectors = connectors if connectors is not None else build_connectors(config)
    for c in connectors:
        default = getattr(c, "default_enabled", None)
        if default is None or config.demo:
            default = connector_enabled_default(config, c.id)
        store.ensure_connector(conn, c.id, enabled=bool(default))
    settings = RuntimeSettings(conn, config)

    def current_collector() -> CollectorConfig:
        if config.demo:
            return effective_config({}, None)
        return effective_config(config.raw, conn, settings.get("collector.enabled"))

    collector = current_collector()
    register_sources(conn, collector)
    config_path = config.data_dir / CONFIG_FILE
    mcp_path = config.data_dir / mcp_config.FILE
    live = Live(collector, config_stamp=_stamp(config_path), mcp_stamp=_stamp(mcp_path))

    def graph_auth() -> MsalAuth | None:
        c = next((c for c in scheduler_connectors() if isinstance(c, MsGraphConnector)), None)
        return c.auth if c is not None and isinstance(c.auth, MsalAuth) else None

    def gmail_auth() -> GmailAuth | None:
        c = next((c for c in scheduler_connectors() if isinstance(c, GmailConnector)), None)
        return c.auth if c is not None and isinstance(c.auth, GmailAuth) else None

    def scheduler_connectors() -> list[Connector]:
        return list(scheduler.connectors.values())

    def apply_auth_overrides() -> None:
        """Sign-in apps saved from the UI override config.toml."""
        if (auth := graph_auth()) is not None:
            auth.client_id = settings.get("connectors.msgraph.client_id") or auth.client_id
            auth.tenant = settings.get("connectors.msgraph.tenant") or auth.tenant
            saved_email_only = settings.get("connectors.msgraph.email_only")
            if saved_email_only is not None:
                auth.scopes = MAIL_SCOPES if saved_email_only else SCOPES
                for c in scheduler_connectors():
                    if isinstance(c, MsGraphConnector):
                        c.email_only = bool(saved_email_only)
        if (google := gmail_auth()) is not None:
            google.client_id = settings.get("connectors.gmail.client_id") or google.client_id
        saved_host = settings.get("connectors.github.host")
        for c in scheduler_connectors():
            if isinstance(c, GitHubConnector) and saved_host:
                c.host = saved_host  # set in Setup or on the GitHub card

    providers = providers or build_providers()

    def setup_state() -> dict[str, Any]:
        configured = bool(live.collector.sources) or any(
            r["enabled"] for r in store.list_connectors(conn)
        )
        return {
            "needed": not config.demo and not configured and not settings.get("setup.done"),
            "config_error": live.config_error,
        }

    def snapshot() -> dict[str, Any]:
        return {
            "version": __version__,
            "demo": config.demo,
            "server_time": utcnow(),
            "cards": {
                "order": settings.get("cards.order"),
                "hidden": settings.get("cards.hidden"),
                "max_height_px": settings.get("cards.max_height_px"),
            },
            "connectors": store.list_connectors(conn),
            "items": store.list_items(conn),
            "tasks": tasks.list_tasks(conn),
            "digest": latest_digest(conn),
            "jobs": scheduler.list_jobs(),
            "runs": scheduler.list_runs(limit=50),
            "settings": settings.all(),
            "providers": sorted(providers),
            "agents": agent_service.as_dicts(),
            "agents_error": agent_service.error,
            "handoffs": handoff.list_handoffs(conn),
            "agents_enabled": agents_enabled,
            "spend": analytics.spend(),
            "analytics": analytics.public(),
            "news": news.public(),
            "setup": setup_state(),
            "run_mode": run_mode,
        }

    hub = Hub(snapshot)
    analytics = AnalyticsService(conn, config, settings, hub.broadcast)
    agents_cfg = config.raw.get("agents", {})
    terminals = terminal_manager or TerminalManager(conn)
    terminals.conn = conn
    handoffs_seen: dict[str, Any] = {}

    async def publish_handoffs() -> None:
        """Handoffs, when they changed (a new one, or its agent saved a draft)."""
        current = handoff.list_handoffs(conn)
        if current != handoffs_seen.get("last"):
            handoffs_seen["last"] = current
            await hub.broadcast("handoffs.updated", current)

    async def agents_broadcast(type_: str, payload: Any) -> int:
        sent = await hub.broadcast(type_, payload)
        if type_ == "agents.updated":  # an agent went quiet: it may have saved a draft
            await publish_handoffs()
        return sent

    agent_service = AgentService(
        conn,
        agents_broadcast,
        demo=config.demo,
        interval_s=float(agents_cfg.get("scan_seconds", 10)),
        terminals=terminals,
        detect=bool(agents_cfg.get("detect", True)),
    )
    terminals._on_change = lambda: _spawn(agent_service.refresh())
    background: set[asyncio.Task[Any]] = set()

    def _spawn(coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    agents_enabled = bool(agents_cfg.get("detect", True))
    news = NewsService(conn, config, fetcher=news_fetcher)
    scheduler = Scheduler(
        conn,
        config,
        settings,
        connectors,
        providers,
        hub.broadcast,
        profile=lambda: profile_md.load(config),
        analytics=analytics,
        news=news,
        collector=collector,
    )
    apply_auth_overrides()
    scheduler.seed_jobs()

    # ---------- config reload: edit config.toml or mcp.json, no restart ----------

    async def reload_config() -> dict[str, Any]:
        """Re-read config.toml and apply it: collector sources (new or changed ones run
        right away), connector settings, and everything read live from config. A file that
        doesn't parse leaves the running config alone and shows the error."""
        live.config_stamp = _stamp(config_path)
        if config.demo:
            return setup_state()
        try:
            new_raw = (
                tomllib.loads(config_path.read_text(encoding="utf-8"))
                if config_path.exists()
                else {}
            )
        except (OSError, tomllib.TOMLDecodeError) as exc:
            live.config_error = f"config.toml wasn't applied: {exc}"
            await hub.broadcast("setup.updated", setup_state())
            return setup_state()
        live.config_error = None
        old_raw = dict(config.raw)
        config.raw.clear()
        config.raw.update(new_raw)
        old_cc = old_raw.get("connectors") or {}
        new_cc = new_raw.get("connectors") or {}
        if old_cc != new_cc:
            current = scheduler.connectors
            merged: list[Connector] = []
            for c in build_connectors(config):
                old_sec, new_sec = (
                    _connector_section(old_cc, c.id),
                    _connector_section(new_cc, c.id),
                )
                prev = current.get(c.id)
                if prev is not None and old_sec == new_sec:
                    merged.append(prev)  # unchanged: keep it (and any sign-in in progress)
                    continue
                merged.append(c)
                store.ensure_connector(conn, c.id, enabled=connector_enabled_default(config, c.id))
                was = (old_sec or {}).get("enabled") if isinstance(old_sec, dict) else None
                now_on = (new_sec or {}).get("enabled") if isinstance(new_sec, dict) else None
                if now_on is not None and now_on != was:  # `enabled` edited in config.toml
                    store.set_connector_enabled(conn, c.id, bool(now_on))
            scheduler.set_connectors(merged)
            apply_auth_overrides()
        await apply_collector()
        await hub.broadcast("settings.updated", settings.all())
        return setup_state()

    async def apply_collector() -> None:
        """Recompute the collector from config.toml + the database and apply it. Sources
        that are new or changed run right away."""
        new_c = current_collector()
        register_sources(conn, new_c)
        live.collector = new_c
        scheduler.set_collector(new_c)
        await hub.broadcast("connectors.updated", store.list_connectors(conn))
        await hub.broadcast("jobs.updated", {"jobs": scheduler.list_jobs(), "runs": []})
        await hub.broadcast("setup.updated", setup_state())

    async def mcp_changed() -> None:
        """mcp.json changed: the next run looks at the tools again."""
        live.mcp_stamp = _stamp(mcp_path)
        mark_stale(conn)
        scheduler.collect_soon()

    def refresh_brief() -> None:
        """Rewrite agents.md (it only changes on disk when its content does)."""
        live.brief_at = datetime.now(UTC)
        if config.demo:
            return
        try:
            agent_brief.refresh(conn, config, settings)
            live.brief_error = None
        except agent_brief.BriefError as exc:
            live.brief_error = str(exc)
        except OSError as exc:
            live.brief_error = f"couldn't write {agent_brief.FILE}: {exc}"

    def db_version() -> int:
        return int(conn.execute("PRAGMA data_version").fetchone()[0])

    async def watch_files() -> None:
        """Pick up changes made outside this page: config.toml, mcp.json, and the database
        (`homebase setup` in a terminal). Refresh the agent brief daily."""
        version = db_version()
        while True:
            await asyncio.sleep(WATCH_INTERVAL_S)
            try:
                if _stamp(config_path) != live.config_stamp:
                    await reload_config()
                if _stamp(mcp_path) != live.mcp_stamp:
                    await mcp_changed()
                if (v := db_version()) != version:  # another process committed
                    version = v
                    apply_auth_overrides()
                    await apply_collector()
                    await hub.broadcast("settings.updated", settings.all())
                if live.brief_at is None or datetime.now(UTC) - live.brief_at > BRIEF_EVERY:
                    refresh_brief()
            except Exception:  # never let a bad edit stop the watcher
                log.exception("config reload failed")

    async def demo_warmup() -> None:
        """Populate the demo Home: sync, triage everything, write a Brief."""
        for cid in scheduler.connectors:
            await scheduler.run_job(f"sync:{cid}", "manual", chain=False)
        for _ in range(DEMO_TRIAGE_MAX_BATCHES):
            run = await scheduler.run_job("triage", "manual", chain=False)
            if not run["items_in"]:
                break
        await scheduler.run_job("digest", "manual", chain=False)
        await scheduler.run_job("news", "manual", chain=False)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if config.demo:
            analytics.seed_demo()
            await demo_warmup()
            await agent_service.refresh()
        else:
            killed = cleanup_orphans(conn)  # PID + command-line identity must match
            if killed:
                log.warning("killed %d orphaned managed session(s): %s", len(killed), killed)
        agent_service.start_status_tick()
        watcher: asyncio.Task[None] | None = None
        if not config.demo:
            await asyncio.to_thread(clean_stale_run_dirs)
        if scheduler_loop:
            scheduler.start()
            if agents_enabled:
                agent_service.start()
            analytics.start()
            if not config.demo:
                watcher = asyncio.create_task(watch_files())
        yield
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
        await terminals.shutdown()
        await analytics.stop()
        await agent_service.stop()
        await scheduler.stop()
        conn.close()

    app = FastAPI(
        title="Homebase",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.conn = conn
    app.state.hub = hub
    app.state.scheduler = scheduler
    app.state.settings = settings
    app.state.agents = agent_service

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not host_ok(request.headers.get("host"), port):
            return JSONResponse({"error": "forbidden host"}, status_code=403)
        if not origin_ok(request.headers.get("origin"), port):
            return JSONResponse({"error": "forbidden origin"}, status_code=403)
        if request.method in MUTATING and not token_ok(token, request.headers.get(TOKEN_HEADER)):
            return JSONResponse({"error": "missing or bad session token"}, status_code=401)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith(("/static/", "/image/")):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        page = page.replace("{{HOMEBASE_TOKEN}}", html.escape(token, quote=True))
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; connect-src 'self' ws://127.0.0.1:* ws://localhost:*;"
                    " img-src 'self' data:; style-src 'self'; script-src 'self';"
                    " frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "demo": config.demo, "seq": hub.seq}

    @app.get("/api/snapshot")
    async def get_snapshot() -> dict[str, Any]:
        return {"seq": hub.seq, "payload": snapshot()}

    # ---------- items ----------

    @app.get("/api/items")
    async def get_items(
        source: str | None = None, kind: str | None = None, include_done: bool = False
    ) -> list[dict[str, Any]]:
        items = store.list_items(conn, include_done=include_done)
        return [
            i
            for i in items
            if (source is None or i["source"] == source) and (kind is None or i["kind"] == kind)
        ]

    async def _update_item(item_id: int, **fields: Any) -> dict[str, Any]:
        if store.get_item(conn, item_id) is None:
            raise HTTPException(404, "item not found")
        store.set_item_state(conn, item_id, **fields)
        item = store.get_item(conn, item_id)
        assert item is not None
        await hub.broadcast("items.upserted", [item])
        return item

    @app.post("/api/items/{item_id}/done")
    async def mark_done(item_id: int) -> dict[str, Any]:
        return await _update_item(item_id, done_at=utcnow())

    @app.post("/api/items/{item_id}/undone")
    async def mark_undone(item_id: int) -> dict[str, Any]:
        return await _update_item(item_id, done_at=None)

    @app.post("/api/items/{item_id}/snooze")
    async def snooze(item_id: int, body: SnoozeBody) -> dict[str, Any]:
        until = body.until if body.until.tzinfo else body.until.replace(tzinfo=UTC)
        return await _update_item(
            item_id, snoozed_until=until.astimezone(UTC).isoformat(timespec="seconds")
        )

    @app.post("/api/items/{item_id}/dismiss-action")
    async def dismiss_action(item_id: int) -> dict[str, Any]:
        """Hide an item's suggested next step; the item itself stays."""
        return await _update_item(item_id, action_dismissed_at=utcnow())

    # ---------- handoffs: suggested next steps, started in the user's own agent ----------

    def _handoff_item(item_id: int) -> dict[str, Any]:
        try:
            item = handoff.load_item(conn, item_id)
        except KeyError:
            raise HTTPException(404, "item not found") from None
        if item["action"] is None:
            raise HTTPException(422, "This item has no suggested next step.")
        return item

    @app.get("/api/handoffs")
    async def get_handoffs() -> list[dict[str, Any]]:
        return handoff.list_handoffs(conn)

    @app.get("/api/items/{item_id}/handoff-brief")
    async def handoff_brief(item_id: int) -> dict[str, Any]:
        """The instructions a handoff would give, to paste into a session of your own."""
        item = _handoff_item(item_id)
        return {"text": handoff.build_brief(item, item["action"])}

    @app.post("/api/handoffs")
    async def start_handoff(body: HandoffBody) -> dict[str, Any]:
        """Start the user's own agent on an item's suggested next step (their click)."""
        if config.demo:
            raise HTTPException(
                422, "Demo mode doesn't start agents. Copy prompt shows what the agent would get."
            )
        item = _handoff_item(body.item_id)
        provider = handoff.SESSION_PROVIDER.get(settings.get("ai.default_provider"), "claude_code")
        ref = handoff.pr_ref(item["url"], item["raw"])
        spec = handoff.ACTIONS[item["action"]]
        candidates = handoff.candidate_folders(conn, ref) if spec.needs_pr and ref else []
        try:
            plan = await asyncio.to_thread(
                handoff.prepare, item, config.data_dir, provider, candidates, body.folder
            )
        except handoff.NeedFolder as exc:
            raise HTTPException(409, str(exc)) from None
        except (handoff.HandoffError, OSError) as exc:
            raise HTTPException(422, str(exc)) from None
        if plan.ref is not None and plan.clone is not None:
            handoff.remember(conn, plan.ref, plan.clone)
        session = await _launch(provider, str(plan.workdir), None, plan.args)
        handoff_id = handoff.record(conn, item["id"], plan, provider, session["id"])
        await publish_handoffs()
        return {"handoff_id": handoff_id, "session": session}

    @app.get("/api/handoffs/{handoff_id}/draft")
    async def handoff_draft(handoff_id: int) -> dict[str, Any]:
        text = handoff.read_draft(conn, handoff_id)
        if text is None:
            raise HTTPException(404, "no draft yet")
        return {"text": text}

    @app.post("/api/items/{item_id}/task")
    async def item_to_task(item_id: int) -> dict[str, Any]:
        item = store.get_item(conn, item_id)
        if item is None:
            raise HTTPException(404, "item not found")
        tid = tasks.create(conn, item["summary"] or item["title"] or "Follow up", item_id=item_id)
        return await _publish_task(tid)

    # ---------- tasks ----------

    async def _publish_task(task_id: int) -> dict[str, Any]:
        task = tasks.get(conn, task_id)
        assert task is not None
        await hub.broadcast("tasks.upserted", [task])
        return task

    @app.get("/api/tasks")
    async def get_tasks() -> list[dict[str, Any]]:
        return tasks.list_tasks(conn)

    @app.post("/api/tasks")
    async def create_task(body: TaskBody) -> dict[str, Any]:
        if body.item_id is not None and store.get_item(conn, body.item_id) is None:
            raise HTTPException(404, "item not found")
        due = body.due.isoformat() if body.due else None
        return await _publish_task(tasks.create(conn, body.title, item_id=body.item_id, due=due))

    @app.post("/api/tasks/{task_id}/{action}")
    async def task_action(task_id: int, action: str) -> dict[str, Any]:
        try:
            tasks.transition(conn, task_id, action)
        except KeyError:
            raise HTTPException(404, "task not found") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return await _publish_task(task_id)

    # ---------- news ----------

    @app.get("/api/news")
    async def get_news() -> dict[str, Any]:
        return news.public()

    @app.post("/api/news/{news_id}/open")
    async def open_news(news_id: int) -> dict[str, Any]:
        """The user clicked a post: it stops counting as new. Idempotent."""
        if not news.mark_opened(news_id):
            raise HTTPException(404, "news item not found")
        view = news.public()
        await hub.broadcast("news.updated", view)
        return view

    # ---------- jobs ----------

    @app.get("/api/jobs")
    async def get_jobs() -> dict[str, Any]:
        return {"jobs": scheduler.list_jobs(), "runs": scheduler.list_runs(limit=100)}

    @app.post("/api/jobs/{job_id}/run")
    async def run_job(job_id: str) -> dict[str, Any]:
        if scheduler.get_job(job_id) is None:
            raise HTTPException(404, "job not found")
        run = await scheduler.run_now(job_id)
        if run is None:
            raise HTTPException(409, "job is already running")
        return run

    @app.patch("/api/jobs/{job_id}")
    async def patch_job(job_id: str, body: JobPatch) -> dict[str, Any]:
        job = scheduler.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        if body.enabled is not None:
            conn.execute("UPDATE jobs SET enabled = ? WHERE id = ?", (int(body.enabled), job_id))
        if body.provider is not None:
            if body.provider and body.provider not in providers:
                raise HTTPException(422, f"unknown provider {body.provider}")
            conn.execute(
                "UPDATE jobs SET provider = ? WHERE id = ?", (body.provider or None, job_id)
            )
        if body.model is not None:
            conn.execute("UPDATE jobs SET model = ? WHERE id = ?", (body.model or None, job_id))
        await hub.broadcast("jobs.updated", {"jobs": scheduler.list_jobs(), "runs": []})
        updated = scheduler.get_job(job_id)
        assert updated is not None
        return updated

    @app.post("/api/sync")
    async def sync_now() -> dict[str, Any]:
        enabled = [cid for cid in scheduler.connectors if store.connector_enabled(conn, cid)]
        # Claude connectors are read by the collect job: start it too, without waiting
        # (an agent run takes a minute). Its items arrive over the websocket.
        collect = scheduler.get_job("collect")
        reading = any(store.connector_enabled(conn, s.id) for s in live.collector.sources)
        collecting = bool(
            collect and collect["enabled"] and reading and scheduler.launch("collect", "manual")
        )
        runs = await asyncio.gather(*[scheduler.run_now(f"sync:{cid}") for cid in enabled])
        changed = sum((r or {}).get("items_out") or 0 for r in runs)
        return {"changed": changed, "connectors": len(enabled), "collecting": collecting}

    # ---------- agents (observe only; no endpoint ever writes to a terminal) ----------

    @app.get("/api/agents")
    async def get_agents() -> dict[str, Any]:
        return {
            "agents": agent_service.as_dicts(),
            "error": agent_service.error,
            "enabled": agents_enabled,
        }

    @app.get("/api/agents/{agent_id}")
    async def get_agent(agent_id: str) -> dict[str, Any]:
        agent = agent_service.get(agent_id)
        if agent is None:
            raise HTTPException(404, "agent session not found (it may have ended)")
        return agent

    def external_target(agent_id: str) -> tuple[int, float]:
        agent = agent_service.get(agent_id)
        if (
            agent is None
            or agent["tier"] != "detected"
            or agent_id.startswith("demo:")
            or agent.get("pid") is None
            or not agent.get("started_at")
        ):
            raise ValueError("No running external terminal was found for this agent.")
        return int(agent["pid"]), datetime.fromisoformat(agent["started_at"]).timestamp()

    @app.get("/api/agents/{agent_id}/screen")
    async def get_agent_screen(agent_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            pid, started = external_target(agent_id)
            return await asyncio.to_thread(console_io.read_screen, pid, started)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/terminals")
    async def list_terminals() -> list[dict[str, Any]]:
        return terminals.list()

    async def _launch(
        provider: str, cwd: str, resume: str | None, args: list[str] | None = None
    ) -> dict[str, Any]:
        try:
            session = terminals.launch(provider, cwd, resume=resume, args=args)
        except (ValueError, FileNotFoundError, NotADirectoryError) as exc:
            raise HTTPException(422, str(exc)) from None
        except Exception as exc:  # PTY spawn failures are shown, never swallowed
            raise HTTPException(500, f"could not start terminal: {exc}") from None
        await agent_service.refresh()
        return session.public()

    @app.post("/api/terminals")
    async def launch_terminal(body: LaunchBody) -> dict[str, Any]:
        return await _launch(body.provider, body.cwd, body.resume)

    @app.post("/api/terminals/{session_id}/kill")
    async def kill_terminal(session_id: str) -> dict[str, Any]:
        try:
            terminals.kill(session_id)
        except KeyError:
            raise HTTPException(404, "terminal not found") from None
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/adopt")
    async def adopt_agent(agent_id: str) -> dict[str, Any]:
        """Resume a detected session inside Homebase (the user closes the original)."""
        agent = agent_service.get(agent_id)
        if agent is None or agent["tier"] != "detected":
            raise HTTPException(404, "detected session not found")
        if not agent.get("session_ref") or not agent.get("cwd"):
            raise HTTPException(422, "can't resume: no session id or folder for this session")
        return await _launch(agent["provider"], agent["cwd"], agent["session_ref"])

    @app.post("/api/agents/{agent_id}/focus")
    async def focus_agent(agent_id: str) -> dict[str, Any]:
        """Bring a detected session's terminal window to the front. Never types into it."""
        agent = agent_service.get(agent_id)
        if agent is None:
            raise HTTPException(404, "agent session not found (it may have ended)")
        if agent["tier"] != "detected":
            raise HTTPException(422, "this session runs inside Homebase; it's on this page")
        if agent_id.startswith("demo:") or agent.get("pid") is None:
            return focus.FocusResult(
                False, "none", None, "Demo session: there's no real terminal to show."
            ).public()
        started = agent.get("started_at")
        started_ts = datetime.fromisoformat(started).timestamp() if started else None
        result = await asyncio.to_thread(
            focus.focus_terminal, agent["pid"], agent.get("cwd"), started_ts
        )
        return result.public()

    @app.post("/api/agents/refresh")
    async def refresh_agents() -> dict[str, Any]:
        await agent_service.refresh()
        return {"agents": agent_service.as_dicts(), "error": agent_service.error}

    # ---------- analytics ----------

    def _range(start: str | None, end: str | None) -> tuple[str, str]:
        today = local_date(datetime.now(UTC).isoformat(), analytics.tz)
        end_d = end or today
        try:
            start_d = start or (date.fromisoformat(end_d) - timedelta(days=29)).isoformat()
            if date.fromisoformat(start_d) > date.fromisoformat(end_d):
                raise ValueError("start is after end")
        except ValueError as exc:
            raise HTTPException(422, f"bad date range: {exc}") from None
        return start_d, end_d

    @app.get("/api/analytics")
    async def get_analytics(
        start: str | None = None,
        end: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        origin: str | None = None,
        feature: str | None = None,
        stack: str = "provider",
    ) -> dict[str, Any]:
        start_d, end_d = _range(start, end)
        filters = {"provider": provider, "model": model, "origin": origin, "feature": feature}
        data = report(
            conn, start_day=start_d, end_day=end_d, tz=analytics.tz, filters=filters, stack=stack
        )
        eff = data["efficiency"]
        eff["triage_batch_fill_pct"] = batch_fill_rate(
            eff.get("avg_triage_batch"), int(settings.get("triage.batch_size"))
        )
        return {**data, "meta": analytics.public()}

    @app.get("/api/analytics.csv")
    async def get_analytics_csv(
        start: str | None = None,
        end: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        origin: str | None = None,
        feature: str | None = None,
    ) -> Response:
        start_d, end_d = _range(start, end)
        filters = {"provider": provider, "model": model, "origin": origin, "feature": feature}
        body = events_csv(conn, start_day=start_d, end_day=end_d, tz=analytics.tz, filters=filters)
        filename = f"homebase-usage-{start_d}-{end_d}.csv"
        return Response(
            body,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/analytics/ingest")
    async def ingest_now() -> dict[str, Any]:
        return {"events": await analytics.ingest_once(), **analytics.public()}

    @app.post("/api/pricing/reload")
    async def reload_pricing() -> dict[str, Any]:
        analytics.pricing.reload()
        return analytics.pricing.public()

    # ---------- connectors ----------

    def token_secret(connector_id: str) -> str | None:
        c = scheduler.connectors.get(connector_id)
        if isinstance(c, GitHubConnector):
            return c.pat_secret  # per host
        return TOKEN_SECRETS.get(connector_id)

    def _connector(connector_id: str) -> Connector:
        c = scheduler.connectors.get(connector_id)
        if c is None:
            raise HTTPException(404, "connector not found")
        return c

    def _connector_view() -> list[dict[str, Any]]:
        rows = store.list_connectors(conn)
        for r in rows:
            r["ai_allowed"] = settings.get(f"connectors.{r['id']}.ai_allowed") is not False
            if r["id"] == "msgraph" and (auth := graph_auth()) is not None:
                r["graph"] = {
                    "client_id": auth.client_id,
                    "tenant": auth.tenant,
                    "account": auth.account_name(),
                    "login": auth.login.public(),
                    "email_only": auth.scopes == MAIL_SCOPES,
                }
            if r["id"] == "gmail" and (google := gmail_auth()) is not None:
                r["gmail"] = {
                    "client_id": google.client_id,
                    "account": google.account_name(),
                    "has_client_secret": bool(get_secret(GMAIL_CLIENT_SECRET)),
                }
            secret = token_secret(r["id"])
            r["has_token"] = secret is not None and get_secret(secret) is not None
            if r["id"] == "github" and isinstance(
                gh := scheduler.connectors.get("github"), GitHubConnector
            ):
                r["github"] = {"host": gh.host}
        return rows

    async def _publish_connectors() -> list[dict[str, Any]]:
        await hub.broadcast("connectors.updated", store.list_connectors(conn))
        return _connector_view()

    @app.get("/api/connectors")
    async def get_connectors() -> list[dict[str, Any]]:
        return _connector_view()

    @app.patch("/api/connectors/{connector_id}")
    async def patch_connector(connector_id: str, body: ConnectorPatch) -> list[dict[str, Any]]:
        if connector_id.startswith(COLLECTOR_PREFIX):
            return await _patch_collector_source(connector_id, body)
        c = _connector(connector_id)
        if body.ai_allowed is not None:
            settings.set(f"connectors.{c.id}.ai_allowed", body.ai_allowed)
            await hub.broadcast("settings.updated", settings.all())
        if body.enabled is not None:
            if body.enabled and c.id == "github":
                await github_host_from_gh()
            store.set_connector_enabled(conn, c.id, body.enabled)
            if body.enabled:
                scheduler.launch(f"sync:{c.id}", "manual")  # sync right away
        return await _publish_connectors()

    async def github_host_from_gh() -> None:
        """No GitHub host set yet: use gh's, if it's logged in to just one (a GitHub
        Enterprise user's gh often knows nothing about github.com)."""
        if github_host(config, settings):
            return
        found, _ = await accounts.gh_accounts()
        host = accounts.default_gh_host(found)
        if host != "github.com":
            settings.set("connectors.github.host", host)
            apply_auth_overrides()

    async def _patch_collector_source(
        connector_id: str, body: ConnectorPatch
    ) -> list[dict[str, Any]]:
        """Collector sources: on/off only. The agent reads them directly, so there is no
        separate "send content to AI" switch."""
        if live.collector.source(connector_id) is None:
            raise HTTPException(404, "collector source not found")
        if body.ai_allowed is not None:
            raise HTTPException(422, "collector sources are read by the AI agent itself")
        if body.enabled is not None:
            await set_source_on(connector_id, body.enabled)
        return await _publish_connectors()

    @app.post("/api/connectors/{connector_id}/check")
    async def check_connector(connector_id: str) -> list[dict[str, Any]]:
        c = _connector(connector_id)
        store.record_health(conn, c.id, await c.health(), synced=False)
        return await _publish_connectors()

    @app.put("/api/connectors/{connector_id}/token")
    async def put_token(connector_id: str, body: TokenBody) -> list[dict[str, Any]]:
        _connector(connector_id)
        secret = token_secret(connector_id)
        if secret is None:
            raise HTTPException(422, "this connector doesn't use a pasted token")
        try:
            set_secret(secret, body.token.strip())  # OS keyring only; never echoed back
        except Exception as exc:
            raise HTTPException(500, f"could not store token in the OS keyring: {exc}") from None
        return await check_connector(connector_id)

    @app.delete("/api/connectors/{connector_id}/token")
    async def delete_token(connector_id: str) -> list[dict[str, Any]]:
        _connector(connector_id)
        secret = token_secret(connector_id)
        if secret is None:
            raise HTTPException(422, "this connector doesn't use a pasted token")
        delete_secret(secret)
        return await check_connector(connector_id)

    def _graph() -> MsalAuth:
        auth = graph_auth()
        if auth is None:
            raise HTTPException(404, "Microsoft Graph connector not available")
        return auth

    @app.put("/api/connectors/msgraph/app")
    async def put_graph_app(body: GraphAppBody) -> list[dict[str, Any]]:
        auth = _graph()
        client_id, tenant = body.client_id.strip(), body.tenant.strip()
        if not GUID_RE.match(client_id):
            raise HTTPException(422, "client ID must be a GUID from your app registration")
        settings.set("connectors.msgraph.client_id", client_id)
        settings.set("connectors.msgraph.tenant", tenant)
        settings.set("connectors.msgraph.email_only", body.email_only)
        scopes = MAIL_SCOPES if body.email_only else SCOPES
        if (client_id, tenant or "organizations", scopes) != (
            auth.client_id,
            auth.tenant,
            auth.scopes,
        ):
            auth.sign_out()  # a different app means a different token cache
        auth.client_id, auth.tenant = client_id, tenant or "organizations"
        auth.scopes = scopes
        connector = _connector("msgraph")
        if isinstance(connector, MsGraphConnector):
            connector.email_only = body.email_only
        return await check_connector("msgraph")

    @app.post("/api/connectors/msgraph/login")
    async def graph_login() -> dict[str, Any]:
        auth = _graph()

        async def done() -> None:
            await check_connector("msgraph")
            if store.connector_enabled(conn, "msgraph"):
                scheduler.launch("sync:msgraph", "manual")

        try:
            login = await auth.start_device_login(done)
        except ConnectorError as exc:
            raise HTTPException(422, exc.health.message or exc.health.state) from None
        await _publish_connectors()
        return login.public()

    @app.get("/api/connectors/msgraph/login")
    async def graph_login_status() -> dict[str, Any]:
        return _graph().login.public()

    @app.post("/api/connectors/msgraph/logout")
    async def graph_logout() -> list[dict[str, Any]]:
        _graph().sign_out()
        return await check_connector("msgraph")

    # ---------- Gmail desktop OAuth (the callback authenticates with one-time state) ----------

    def _gmail() -> GmailAuth:
        google = gmail_auth()
        if google is None:
            raise HTTPException(404, "Gmail connector not available")
        return google

    @app.put("/api/connectors/gmail/app")
    async def put_gmail_app(body: GmailAppBody) -> list[dict[str, Any]]:
        google = _gmail()
        client_id = body.client_id.strip()
        if not client_id.endswith(".apps.googleusercontent.com"):
            raise HTTPException(422, "Use the client ID from a Google Desktop app registration")
        if client_id != google.client_id and not body.client_secret:
            raise HTTPException(422, "Save the client secret for the new Google app as well")
        if body.client_secret:
            try:
                set_secret(GMAIL_CLIENT_SECRET, body.client_secret.strip())
            except Exception:
                raise HTTPException(
                    500, "Could not store Google credentials in the OS keyring"
                ) from None
        if client_id != google.client_id:
            google.sign_out()
        google.client_id = client_id
        settings.set("connectors.gmail.client_id", client_id)
        return await _publish_connectors()

    @app.post("/api/connectors/gmail/login")
    async def gmail_login() -> dict[str, str]:
        try:
            url = _gmail().begin_login(f"http://127.0.0.1:{port}/api/connectors/gmail/callback")
        except ConnectorError as exc:
            raise HTTPException(422, exc.health.message) from None
        return {"authorization_url": url}

    @app.get("/api/connectors/gmail/callback", response_class=HTMLResponse)
    async def gmail_callback(state: str = "", code: str = "", error: str = "") -> HTMLResponse:
        try:
            await _gmail().finish_login(state, code, error)
        except ConnectorError as exc:
            message, status = exc.health.message or "Sign-in failed", 400
        except httpx.HTTPError:
            message, status = (
                "Could not reach Google. Return to Homebase and try signing in again.",
                502,
            )
        except Exception:
            message, status = (
                "Could not save the Gmail sign-in. Check your OS keyring and retry.",
                500,
            )
        else:
            message, status = "Gmail connected. Return to Homebase; you can close this tab.", 200
            await check_connector("gmail")
            if store.connector_enabled(conn, "gmail"):
                scheduler.launch("sync:gmail", "manual")
        return HTMLResponse(
            "<!doctype html><title>Homebase Gmail sign-in</title><p>"
            + html.escape(message)
            + "</p>",
            status_code=status,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
            },
        )

    @app.post("/api/connectors/gmail/logout")
    async def gmail_logout() -> list[dict[str, Any]]:
        _gmail().sign_out()
        return await check_connector("gmail")

    # ---------- agent collector: Claude connectors, sources, test, scan (SQLite) ----------

    def _no_demo() -> None:
        if config.demo:
            raise HTTPException(422, "demo mode uses fake data and saves no setup")

    def collector_view() -> dict[str, Any]:
        c = live.collector
        rows = {r["id"]: r for r in store.list_connectors(conn)}
        servers = list_servers(conn)
        toggles = setup_logic.ui_sources(c)
        visible = {s["name"] for s in servers} | mcp_config.server_names(mcp_path)
        hidden = [f.public() for f in mcp_config.find_servers() if f.name not in visible]
        out_servers = []
        for sv in servers:
            toggle = toggles.get(sv["name"])
            row = rows.get(toggle.id) if toggle else None
            out_servers.append(
                {
                    "name": sv["name"],
                    "label": pretty_server(sv["name"]),
                    "status": sv["status"],
                    "origin": sv["origin"],
                    "note": sv["note"],
                    "counts": tool_counts(sv["tools"]),
                    "source": toggle.name if toggle else None,
                    "on": bool(row and row["enabled"]),
                    "suggested": setup_logic.is_suggested(sv["name"]),
                }
            )
        sources = []
        for src in c.sources:
            row = rows.get(src.id) or {}
            sources.append(
                {
                    **src.public(),
                    "enabled": bool(row.get("enabled")),
                    "health": row.get("health"),
                    "health_msg": row.get("health_msg"),
                    "last_sync_at": row.get("last_sync_at"),
                    "first_found": row.get("first_found"),
                    "last_found": row.get("last_found"),
                    "thin": thin_first_read(src, row.get("first_found"), row.get("last_found")),
                }
            )
        collect = scheduler.get_job("collect")
        return {
            "enabled": c.enabled,
            "every_minutes": c.every_minutes,
            "servers": out_servers,
            "sources": sources,
            "broken": [{"id": cid, "message": msg} for cid, msg in c.broken],
            "hidden": hidden,
            "kinds": ITEM_KINDS,
            "next_run_at": collect["next_run_at"] if collect and collect["enabled"] else None,
            "config_error": live.config_error,
        }

    @app.get("/api/collector")
    async def get_collector() -> dict[str, Any]:
        return collector_view()

    @app.put("/api/collector")
    async def put_collector(body: CollectorPatch) -> dict[str, Any]:
        _no_demo()
        if body.enabled is not None:
            settings.set("collector.enabled", body.enabled)
            await apply_collector()
        return collector_view()

    async def _sources_changed() -> None:
        await apply_collector()
        refresh_brief()

    async def set_source_on(cid: str, on: bool) -> None:
        """Turn a collector source on or off. On also turns reading on, and reads it soon."""
        store.set_connector_enabled(conn, cid, on)
        if on and not live.collector.enabled:
            settings.set("collector.enabled", True)
        await _sources_changed()
        if on:
            scheduler.collect_soon()

    @app.put("/api/collector/servers/{server}")
    async def toggle_server(server: str, body: ServerToggle) -> dict[str, Any]:
        """A Claude connector's on/off switch: on makes (or re-enables) a source that reads
        that server, with settings suggested from its name; off just pauses it."""
        _no_demo()
        known = {sv["name"] for sv in list_servers(conn)}
        if server not in known:
            raise HTTPException(404, "unknown server: scan first")
        try:
            name = setup_logic.switch_server(conn, settings, config.raw, server, body.on)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if name is not None:
            await _sources_changed()
            if body.on:
                scheduler.collect_soon()
        return collector_view()

    def _ui_source(name: str) -> None:
        src = live.collector.source(COLLECTOR_PREFIX + name)
        if src is not None and src.origin == "config":
            raise HTTPException(409, f"{name!r} is defined in config.toml: edit it there")

    @app.put("/api/collector/sources/{name}")
    async def put_source(name: str, body: SourceBody) -> dict[str, Any]:
        _no_demo()
        _ui_source(name)
        entry = {"name": name, **body.model_dump()}
        if not entry["servers"] and not entry["tools"]:
            raise HTTPException(422, "pick at least one server (or list exact tools)")
        try:
            src = save_source(conn, entry)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await set_source_on(src.id, True)
        return collector_view()

    @app.delete("/api/collector/sources/{name}")
    async def remove_source(name: str) -> dict[str, Any]:
        _no_demo()
        _ui_source(name)
        if not delete_db_source(conn, name):
            raise HTTPException(404, "collector source not found")
        await _sources_changed()
        return collector_view()

    @app.post("/api/collector/sources/{name}/test")
    async def test_source(name: str) -> dict[str, Any]:
        """Run the collector for this one source now and say what happened."""
        src = live.collector.source(COLLECTOR_PREFIX + name)
        if src is None:
            raise HTTPException(404, "collector source not found")
        if not live.collector.enabled:
            raise HTTPException(409, "the collector is off: turn it on first")
        if scheduler.get_job("collect") is None:
            raise HTTPException(409, "the collect job isn't set up yet")
        task = scheduler.launch("collect", "manual", only=[src.id])
        if task is None:
            raise HTTPException(409, "a collect run is already in progress; try again in a moment")
        run = await task
        row = next((r for r in store.list_connectors(conn) if r["id"] == src.id), {})
        stored = conn.execute("SELECT COUNT(*) FROM items WHERE source = ?", (src.id,)).fetchone()[
            0
        ]
        return {"run": run, "source": row, "items_stored": stored}

    @app.post("/api/collector/scan")
    async def scan_tools() -> dict[str, Any]:
        """The honest scan (one small Haiku call). Refused while AI is off."""
        _no_demo()
        if settings.get("ai.kill_switch"):
            raise HTTPException(409, "AI is off (kill switch): turn it on to scan")
        provider = providers.get("claude_cli")
        if provider is None:
            raise HTTPException(422, "the claude CLI provider isn't available")
        report, run = await run_scan(provider, config.data_dir, conn)
        if run is not None:
            record_usage(
                conn,
                run.result.usage,
                origin="homebase",
                feature="scan",
                provider=provider.id,
                model=run.result.model,
                job_run_id=None,
                at=utcnow(),
                pricing=analytics.pricing,
            )
        refresh_brief()
        return {**report.public(), "collector": collector_view()}

    # ---------- setup (first run, or any time from Settings) ----------

    @app.get("/api/setup")
    async def get_setup() -> dict[str, Any]:
        claude, codex, (gh_list, gh_problem) = await asyncio.gather(
            accounts.claude_account(), accounts.codex_account(), accounts.gh_accounts()
        )
        gh_host = github_host(config, settings)
        if not config.demo:  # the agent brief mentions these
            agent_brief.remember_accounts(settings, claude, codex, gh_list)
        have = mcp_config.server_names(mcp_path)
        found = await asyncio.to_thread(mcp_config.find_servers)
        return {
            **setup_state(),
            "demo": config.demo,
            "python": setup_logic.python_report(),
            "data_dir": str(config.data_dir),
            "ai": {
                "default_provider": settings.get("ai.default_provider"),
                "claude": claude.public(),
                "codex": codex.public(),
            },
            "import": [f.public() for f in found if f.name not in have],
            "collector": collector_view(),
            "github": {
                "accounts": [a.public() for a in gh_list],
                "problem": gh_problem,
                "host": gh_host,
                "suggested": accounts.default_gh_host(gh_list, gh_host),
                "enabled": store.connector_enabled(conn, "github"),
            },
        }

    @app.post("/api/setup/import")
    async def import_servers(body: ImportBody) -> dict[str, Any]:
        _no_demo()
        found = {f.id: f for f in await asyncio.to_thread(mcp_config.find_servers)}
        unknown = [i for i in body.ids if i not in found]
        if unknown:
            raise HTTPException(404, f"not found: {', '.join(unknown)}")
        mode: mcp_config.Mode = "env" if body.mode == "env" else "keyring"
        plans = [mcp_config.plan_import(found[i], mode) for i in body.ids]
        names = [pl.name for pl in plans]
        if len(set(names)) != len(names):
            raise HTTPException(422, "two of those servers have the same name; import one")
        try:
            notes = mcp_config.apply_import(mcp_path, plans)
        except ValueError as exc:
            raise HTTPException(422, f"{mcp_path.name}: {exc}") from None
        except Exception as exc:  # keyring failures are shown, never swallowed
            raise HTTPException(500, f"couldn't store a secret in the OS keyring: {exc}") from None
        await mcp_changed()
        return {"notes": notes, "servers": [pl.public() for pl in plans]}

    @app.put("/api/connectors/github/host")
    async def put_github_host(body: HostBody) -> list[dict[str, Any]]:
        """GitHub Enterprise or github.com: saved in SQLite, applied right away."""
        _no_demo()
        try:
            setup_logic.apply(conn, settings, config.raw, github={"host": body.host})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        apply_auth_overrides()
        refresh_brief()
        return await check_connector("github")

    @app.post("/api/setup/done")
    async def setup_done() -> dict[str, Any]:
        settings.set("setup.done", True)
        if not config.demo:  # gh's logins go in profile.md's Me section
            found, _ = await accounts.gh_accounts()
            profile_md.save_me(config.data_dir / profile_md.FILE, profile_md.github_me(found))
        await hub.broadcast("setup.updated", setup_state())
        return setup_state()

    @app.post("/api/config/reload")
    async def post_reload() -> dict[str, Any]:
        return await reload_config()

    # ---------- login service: keep running after the terminal closes ----------

    @app.get("/api/service")
    async def get_service() -> dict[str, Any]:
        installed = await asyncio.to_thread(service.installed)
        return {"run_mode": run_mode, "installed": installed}

    @app.post("/api/service/install")
    async def install_service() -> dict[str, Any]:
        _no_demo()
        explicit = None if config.data_dir == default_data_dir() else config.data_dir
        ok, lines = await asyncio.to_thread(
            service.install, port, config.data_dir, explicit_data_dir=explicit
        )
        if not ok:
            raise HTTPException(500, " · ".join(lines[-2:]))
        takeover = run_mode == "terminal"
        return {"installed": True, "lines": lines, "takes_over_when_terminal_closes": takeover}

    # ---------- agent brief (agents.md): a living note about you for your agents ----------

    def brief_view() -> dict[str, Any]:
        path = config.data_dir / agent_brief.FILE
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        return {
            "path": str(path),
            "text": text,
            "words": agent_brief.count_words(text),
            "max_words": agent_brief.MAX_WORDS,
            "max_note_words": agent_brief.MAX_NOTE_WORDS,
            "notes": settings.get("brief.notes"),
            "error": live.brief_error,
            "links": agent_brief.links_state(),
            "memory_files": {
                "claude": str(agent_brief.claude_memory()),
                "codex": str(agent_brief.codex_memory()),
            },
        }

    @app.get("/api/brief")
    async def get_brief() -> dict[str, Any]:
        return brief_view()

    @app.post("/api/brief/refresh")
    async def post_brief_refresh() -> dict[str, Any]:
        _no_demo()
        refresh_brief()
        return brief_view()

    @app.put("/api/brief/notes")
    async def put_brief_notes(body: NotesBody) -> dict[str, Any]:
        _no_demo()
        try:
            agent_brief.save_notes(conn, config, settings, body.notes)
        except agent_brief.BriefError as exc:
            raise HTTPException(422, str(exc)) from None
        live.brief_error = None
        return brief_view()

    @app.put("/api/brief/links")
    async def put_brief_links(body: LinksBody) -> dict[str, Any]:
        """Opt in (or out) of giving the brief to every Claude Code / Codex session."""
        _no_demo()
        path = config.data_dir / agent_brief.FILE
        if not path.exists():
            refresh_brief()
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        try:
            agent_brief.set_links(path, text, claude=body.claude, codex=body.codex)
        except OSError as exc:
            raise HTTPException(500, f"couldn't update your agent memory file: {exc}") from None
        return brief_view()

    # ---------- providers & settings ----------

    @app.get("/api/providers")
    async def get_providers() -> list[dict[str, Any]]:
        statuses = await asyncio.gather(*[p.available() for p in providers.values()])
        return [
            {"id": s.id, "available": s.available, "version": s.version, "message": s.message}
            for s in statuses
        ]

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return settings.all()

    @app.put("/api/settings")
    async def put_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
        conn.execute("BEGIN")  # all keys apply, or none do
        try:
            for key, value in body.items():
                if key == "ai.default_provider" and value not in providers:
                    raise ValueError(f"unknown provider {value}")
                settings.set(key, value)
            conn.execute("COMMIT")
        except KeyError as exc:
            conn.execute("ROLLBACK")
            raise HTTPException(422, f"unknown setting {exc}") from None
        except (ValueError, TypeError) as exc:
            conn.execute("ROLLBACK")
            raise HTTPException(422, str(exc)) from None
        stopped = scheduler.stop_ai() if body.get("ai.kill_switch") is True else 0
        await hub.broadcast("settings.updated", settings.all())
        await hub.broadcast("jobs.updated", {"jobs": scheduler.list_jobs(), "runs": []})
        return {"settings": settings.all(), "stopped_runs": stopped}

    # ---------- terminal streaming over the WebSocket ----------
    # Only explicit user-input frames on an authenticated browser socket can write:
    # term.input for managed PTYs, term.prompt for an existing Windows console.

    pumps: dict[tuple[int, str], asyncio.Task[None]] = {}

    async def _pump(ws: WebSocket, sid: str, q: asyncio.Queue[str | None]) -> None:
        while True:
            data = await q.get()
            chunks: list[str] = []
            ended = data is None
            if data is not None:
                chunks.append(data)
            while not ended and not q.empty():  # coalesce bursts into one frame
                more = q.get_nowait()
                if more is None:
                    ended = True
                else:
                    chunks.append(more)
            if chunks and not await hub.send_to(
                ws, {"type": "term.output", "id": sid, "data": "".join(chunks)}
            ):
                return
            if ended:
                await hub.send_to(ws, {"type": "term.exit", "id": sid})
                return

    def _detach(ws: WebSocket, sid: str) -> None:
        task = pumps.pop((id(ws), sid), None)
        if task:
            task.cancel()
        terminals.detach(sid, id(ws))

    async def on_ws_message(ws: WebSocket, msg: dict[str, Any]) -> None:
        kind, sid = msg.get("type"), str(msg.get("id", ""))
        try:
            if kind == "term.attach":
                _detach(ws, sid)
                backlog, q = terminals.attach(sid, id(ws))
                session = terminals.sessions[sid]
                await hub.send_to(
                    ws,
                    {
                        "type": "term.snapshot",
                        "id": sid,
                        "data": backlog,
                        "ended": session.ended_at is not None,
                    },
                )
                pumps[(id(ws), sid)] = asyncio.create_task(_pump(ws, sid, q))
            elif kind == "term.detach":
                _detach(ws, sid)
            elif kind == "term.input" and isinstance(msg.get("data"), str):
                terminals.write(sid, msg["data"])
                if isinstance(msg.get("request_id"), str):
                    await hub.send_to(
                        ws,
                        {"type": "term.input_ack", "id": sid, "request_id": msg["request_id"]},
                    )
            elif kind == "term.prompt" and isinstance(msg.get("data"), str):
                pid, started = external_target(sid)
                await asyncio.to_thread(console_io.send_prompt, pid, started, msg["data"])
                await hub.send_to(
                    ws, {"type": "term.input_ack", "id": sid, "request_id": msg.get("request_id")}
                )
            elif kind == "term.resize":
                terminals.resize(sid, int(msg.get("rows", 30)), int(msg.get("cols", 110)))
        except KeyError:
            await hub.send_to(
                ws,
                {
                    "type": "term.error",
                    "id": sid,
                    "message": "no such terminal",
                    "request_id": msg.get("request_id"),
                },
            )
        except (TypeError, ValueError, OSError) as exc:
            await hub.send_to(
                ws,
                {
                    "type": "term.error",
                    "id": sid,
                    "message": str(exc),
                    "request_id": msg.get("request_id"),
                },
            )

    async def on_ws_disconnect(ws: WebSocket) -> None:
        for _, sid in [k for k in pumps if k[0] == id(ws)]:
            _detach(ws, sid)

    hub.on_message = on_ws_message
    hub.on_disconnect = on_ws_disconnect

    # ---------- websocket ----------

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not (
            host_ok(ws.headers.get("host"), port)
            and origin_ok(ws.headers.get("origin"), port)
            and token_ok(token, ws.query_params.get("token"))
        ):
            await ws.close(code=1008)
            return
        await ws.accept()
        await hub.serve(ws)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/image", StaticFiles(directory=STATIC_DIR / "image"), name="image")
    return app
