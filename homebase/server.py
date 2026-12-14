"""FastAPI app: auth middleware, REST routes, WebSocket endpoint, static shell."""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, store, tasks
from .agents import console_io, focus
from .agents.pty_session import TerminalManager, cleanup_orphans
from .agents.service import AgentService
from .analytics.report import batch_fill_rate, events_csv, report
from .analytics.rollup import local_date
from .analytics.service import AnalyticsService
from .brain.digest import latest_digest
from .brain.providers.base import Provider
from .brain.providers.claude_cli import ClaudeCLI
from .brain.providers.codex_cli import CodexCLI
from .brain.providers.fake import FakeProvider
from .collector import PREFIX as COLLECTOR_PREFIX
from .collector import load_collector_config, register_sources
from .connectors.base import Connector, ConnectorError, ConnectorHealth, FetchResult
from .connectors.demo import DemoConnector
from .connectors.github import PAT_SECRET, GitHubConnector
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
from .scheduler import Scheduler
from .security import TOKEN_HEADER, host_ok, origin_ok, token_ok
from .settings import (
    SOURCE_TO_CONNECTOR,
    Config,
    RuntimeSettings,
    load_profile,
)
from .ws import Hub

log = logging.getLogger("homebase.server")
STATIC_DIR = Path(__file__).resolve().parent / "static"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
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
    return [
        *mcp_connectors(config, cfg.get("mcp", [])),
        RssConnector(feeds_from_config(rss), enabled=bool(rss.get("enabled", False))),
        GitHubConnector(
            use_gh_cli=gh.get("use_gh_cli", True),
            include_notifications=gh.get("notifications", True),
        ),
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


class GmailAppBody(BaseModel):
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str | None = Field(default=None, min_length=1, max_length=300)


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
) -> FastAPI:
    conn = open_db(config.db_path)
    connectors = connectors if connectors is not None else build_connectors(config)
    for c in connectors:
        default = getattr(c, "default_enabled", None)
        if default is None or config.demo:
            default = connector_enabled_default(config, c.id)
        store.ensure_connector(conn, c.id, enabled=bool(default))
    collector = load_collector_config({} if config.demo else config.raw)
    register_sources(conn, collector)
    settings = RuntimeSettings(conn, config)

    def graph_auth() -> MsalAuth | None:
        c = next((c for c in connectors if isinstance(c, MsGraphConnector)), None)
        return c.auth if c is not None and isinstance(c.auth, MsalAuth) else None

    if (auth := graph_auth()) is not None:  # UI-set app registration overrides config
        auth.client_id = settings.get("connectors.msgraph.client_id") or auth.client_id
        auth.tenant = settings.get("connectors.msgraph.tenant") or auth.tenant
        saved_email_only = settings.get("connectors.msgraph.email_only")
        if saved_email_only is not None:
            auth.scopes = MAIL_SCOPES if saved_email_only else SCOPES
            for c in connectors:
                if isinstance(c, MsGraphConnector):
                    c.email_only = bool(saved_email_only)

    def gmail_auth() -> GmailAuth | None:
        c = next((c for c in connectors if isinstance(c, GmailConnector)), None)
        return c.auth if c is not None and isinstance(c.auth, GmailAuth) else None

    if (google := gmail_auth()) is not None:
        google.client_id = settings.get("connectors.gmail.client_id") or google.client_id
    providers = providers or build_providers()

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
            "agents_enabled": agents_enabled,
            "spend": analytics.spend(),
            "analytics": analytics.public(),
            "news": news.public(),
        }

    hub = Hub(snapshot)
    analytics = AnalyticsService(conn, config, settings, hub.broadcast)
    agents_cfg = config.raw.get("agents", {})
    terminals = terminal_manager or TerminalManager(conn)
    terminals.conn = conn
    agent_service = AgentService(
        conn,
        hub.broadcast,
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
        profile=lambda: load_profile(config),
        analytics=analytics,
        news=news,
        collector=collector,
    )
    scheduler.seed_jobs()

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
        if scheduler_loop:
            scheduler.start()
            if agents_enabled:
                agent_service.start()
            analytics.start()
        yield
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
        runs = await asyncio.gather(*[scheduler.run_now(f"sync:{cid}") for cid in enabled])
        changed = sum((r or {}).get("items_out") or 0 for r in runs)
        return {"changed": changed, "connectors": len(enabled)}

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

    async def _launch(provider: str, cwd: str, resume: str | None) -> dict[str, Any]:
        try:
            session = terminals.launch(provider, cwd, resume=resume)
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
        start_d = start or (date.fromisoformat(end_d) - timedelta(days=29)).isoformat()
        try:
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
            secret = TOKEN_SECRETS.get(r["id"])
            r["has_token"] = secret is not None and get_secret(secret) is not None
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
            conn.execute(
                "UPDATE connectors SET enabled = ? WHERE id = ?", (int(body.enabled), c.id)
            )
            if body.enabled:
                scheduler.launch(f"sync:{c.id}", "manual")  # sync right away
        return await _publish_connectors()

    async def _patch_collector_source(
        connector_id: str, body: ConnectorPatch
    ) -> list[dict[str, Any]]:
        """Collector sources: on/off only. The agent reads them directly, so there is no
        separate "send content to AI" switch."""
        if collector.source(connector_id) is None:
            raise HTTPException(404, "collector source not found")
        if body.ai_allowed is not None:
            raise HTTPException(422, "collector sources are read by the AI agent itself")
        if body.enabled is not None:
            conn.execute(
                "UPDATE connectors SET enabled = ? WHERE id = ?", (int(body.enabled), connector_id)
            )
            if body.enabled:
                scheduler.launch("collect", "manual")
        return await _publish_connectors()

    @app.post("/api/connectors/{connector_id}/check")
    async def check_connector(connector_id: str) -> list[dict[str, Any]]:
        c = _connector(connector_id)
        store.record_health(conn, c.id, await c.health(), synced=False)
        return await _publish_connectors()

    @app.put("/api/connectors/{connector_id}/token")
    async def put_token(connector_id: str, body: TokenBody) -> list[dict[str, Any]]:
        _connector(connector_id)
        secret = TOKEN_SECRETS.get(connector_id)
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
        secret = TOKEN_SECRETS.get(connector_id)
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
