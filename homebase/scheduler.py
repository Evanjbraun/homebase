"""Job scheduler: an asyncio loop over the `jobs` table (spec section 9).

Why not APScheduler: the jobs table is already the source of truth, and the parts
that matter here (single-flight, AI limits, quiet hours, kill switch, backoff,
chained triage) are custom either way. A 60-line cron matcher (cron.py) plus one
asyncio loop is less code than adapting APScheduler's job stores to our schema.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import profile, store, tasks
from .analytics.service import AnalyticsService
from .brain.cheap import check_effort, default_effort, default_model
from .brain.context import BrainContext
from .brain.digest import latest_digest, run_digest
from .brain.news import run_news_filter
from .brain.providers.base import Provider, ProviderError, Usage
from .brain.rules import apply_rules
from .brain.triage import run_triage
from .collector import PREFIX as COLLECTOR_PREFIX
from .collector import CollectorConfig, run_collect
from .connectors.base import Connector
from .cron import Cron
from .db import utcnow
from .hours import in_window, local_now
from .news import DEFAULT_SCHEDULE as DEFAULT_NEWS_CRON
from .news import NewsService
from .settings import Config, RuntimeSettings
from .sync import sync_connector

log = logging.getLogger("homebase.scheduler")

AI_KINDS = {"triage", "digest", "news", "collect"}
TICK_S = 15
BACKOFF_BASE_S = 60
BACKOFF_CAP_S = 3600
DEFAULT_DIGEST_CRON = ["30 8 * * 1-5", "0 13 * * 1-5"]
Broadcast = Callable[[str, Any], Awaitable[int]]


JobRow = tuple[str, str, str, dict[str, Any], str | None, str | None]


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def _parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Scheduler:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        settings: RuntimeSettings,
        connectors: list[Connector],
        providers: dict[str, Provider],
        broadcast: Broadcast,
        profile: Callable[[], str],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        analytics: AnalyticsService | None = None,
        news: NewsService | None = None,
        collector: CollectorConfig | None = None,
    ) -> None:
        self.analytics = analytics
        self.news = news
        self.collector = collector
        self.conn = conn
        self.config = config
        self.settings = settings
        self.connectors = {c.id: c for c in connectors}
        self.providers = providers
        self.broadcast = broadcast
        self.profile = profile
        self.now = now
        self._running: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._failures: dict[str, int] = {}
        self._ai_running = 0
        self._ai_cond = asyncio.Condition()
        self._loop_task: asyncio.Task[None] | None = None

    # ---------- setup ----------

    def seed_jobs(self) -> None:
        jobs_cfg = self.config.raw.get("jobs", {})

        def cfg(name: str, key: str) -> Any:
            return None if self.config.demo else (jobs_cfg.get(name) or {}).get(key)

        rows = [self._sync_row(cid) for cid in self.connectors]
        rows.append(
            (
                "triage",
                "Triage",
                "triage",
                {"after": "sync"},
                cfg("triage", "provider"),
                cfg("triage", "model"),
            )
        )
        rows.append(
            (
                "digest",
                "Digest",
                "digest",
                {"cron": cfg("digest", "schedule") or DEFAULT_DIGEST_CRON},
                cfg("digest", "provider"),
                cfg("digest", "model"),
            )
        )
        self._insert_jobs(rows)
        if self.news is not None:
            self._seed_news(self.news)
        self._seed_collector(self.collector or CollectorConfig())

    def _seed_collector(self, c: CollectorConfig) -> None:
        """The collect job follows [collector] in config.toml. Turning it off there pauses the
        job (history kept); turning it back on resumes it. A pause from the Jobs page stays."""
        row = self.get_job("collect")
        if not c.active:
            if row is not None and row["enabled"]:
                off = json.dumps({**row["schedule"], "disabled_by_config": True})
                self.conn.execute(
                    "UPDATE jobs SET enabled = 0, schedule = ? WHERE id = 'collect'", (off,)
                )
            return
        schedule = {"every_minutes": c.every_minutes}
        if row is None:
            provider = c.provider or ("fake" if self.config.demo else "claude_cli")
            self.conn.execute(
                "INSERT INTO jobs (id, name, kind, schedule, enabled, provider, model)"
                " VALUES ('collect', 'Collect', 'collect', ?, 1, ?, ?)",
                (json.dumps(schedule), provider, c.model),
            )
        else:  # config.toml wins where it says something; Jobs-page edits stay otherwise
            enabled = row["enabled"] or bool(row["schedule"].get("disabled_by_config"))
            self.conn.execute(
                "UPDATE jobs SET schedule = ?, enabled = ?, provider = COALESCE(?, provider),"
                " model = COALESCE(?, model) WHERE id = 'collect'",
                (json.dumps(schedule), int(enabled), c.provider, c.model),
            )
            if row["schedule"].get("every_minutes") != c.every_minutes:
                self._set_next("collect", None)
        row = self.get_job("collect")
        assert row is not None
        if row["last_run_at"] is None:
            self._set_next("collect", self.now())  # first run right away, not a full interval later
        elif row["next_run_at"] is None:
            self._set_next("collect", self._next_run(row, None))

    def set_collector(self, c: CollectorConfig) -> list[str]:
        """Apply a reloaded [collector]. Sources that are new or changed run right away.
        Returns their ids."""
        old = {s.id: s for s in (self.collector.sources if self.collector else [])}
        self.collector = c
        self._seed_collector(c)
        changed = [s.id for s in c.sources if old.get(s.id) != s]
        if changed and c.active:
            self.collect_soon()
        return changed

    def collect_soon(self) -> None:
        job = self.get_job("collect")
        if job is not None and job["enabled"]:
            self._set_next("collect", self.now())

    def set_connectors(self, connectors: list[Connector]) -> None:
        """Swap in rebuilt connectors (config reload) and add sync jobs for new ones."""
        self.connectors = {c.id: c for c in connectors}
        self._insert_jobs([self._sync_row(cid) for cid in self.connectors])

    def _sync_row(self, cid: str) -> JobRow:
        schedule = {"every_minutes": 5, "working_hours_only": not self.config.demo}
        return (f"sync:{cid}", f"Sync {cid}", f"sync:{cid}", schedule, None, None)

    def _insert_jobs(self, rows: list[JobRow]) -> None:
        """Add jobs that don't exist yet (user edits to existing ones stay) and schedule them."""
        for job_id, name, kind, schedule, provider, model in rows:
            self.conn.execute(
                "INSERT OR IGNORE INTO jobs (id, name, kind, schedule, enabled, provider, model)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                (job_id, name, kind, json.dumps(schedule), provider, model),
            )
            row = self.get_job(job_id)
            if row and row["next_run_at"] is None:
                self._set_next(job_id, self._next_run(row, None))

    def _seed_news(self, news: NewsService) -> None:
        """Off by default in real mode ([news] enabled = true, or the switch on the card)."""
        schedule = news.schedule
        try:
            for expr in schedule:
                Cron(expr)
        except (ValueError, TypeError) as exc:
            log.warning("[news] schedule %r is invalid (%s); using the default", schedule, exc)
            schedule = DEFAULT_NEWS_CRON
        wanted = json.dumps({"cron": schedule})
        self.conn.execute(
            "INSERT OR IGNORE INTO jobs (id, name, kind, schedule, enabled) VALUES"
            " ('news', 'News', 'news', ?, ?)",
            (wanted, int(news.enabled_default)),
        )
        row = self.get_job("news")
        assert row is not None
        if json.dumps(row["schedule"]) != wanted:  # config.toml schedule changed
            self.conn.execute("UPDATE jobs SET schedule = ? WHERE id = 'news'", (wanted,))
            row["schedule"] = {"cron": schedule}
            row["next_run_at"] = None
        if row["next_run_at"] is None:
            self._set_next("news", self._next_run(row, None))

    # ---------- queries ----------

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        job = dict(row)
        job["schedule"] = json.loads(job["schedule"] or "{}")
        job["enabled"] = bool(job["enabled"])
        return job

    def list_jobs(self) -> list[dict[str, Any]]:
        out = []
        for (job_id,) in self.conn.execute("SELECT id FROM jobs ORDER BY kind != 'triage', id"):
            job = self.get_job(job_id)
            assert job is not None
            last = self.conn.execute(
                "SELECT status, error, finished_at FROM job_runs WHERE job_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            job["running"] = job_id in self._running
            job["last_status"] = last["status"] if last else None
            job["last_error"] = last["error"] if last else None
            job["effective_provider"] = self._provider_id(job) if job["kind"] in AI_KINDS else None
            model, effort = (
                self._ai_model(job, job["effective_provider"])
                if job["kind"] in AI_KINDS
                else (job["model"], None)
            )
            job["effective_model"], job["effective_effort"] = model, effort
            out.append(job)
        return out

    def list_runs(self, limit: int = 100, ids: list[int] | None = None) -> list[dict[str, Any]]:
        if ids is not None:
            q = f"SELECT * FROM job_runs WHERE id IN ({','.join('?' * len(ids))})"
            rows = self.conn.execute(q, ids).fetchall() if ids else []
        else:
            rows = self.conn.execute(
                "SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{**dict(r), "usage": json.loads(r["usage"]) if r["usage"] else None} for r in rows]

    def ai_runs_since(self, since: datetime) -> int:
        """AI runs that invoked a model: job runs (retries count once) plus on-demand calls."""
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT COALESCE('run:' || job_run_id, dedupe_key)) FROM usage_events"
            " WHERE origin = 'homebase' AND at >= ?",
            (_iso(since),),
        ).fetchone()
        return int(row[0])

    # ---------- scheduling ----------

    def _next_run(self, job: dict[str, Any], after: datetime | None) -> datetime | None:
        sched = job["schedule"]
        now = self.now()
        if "every_minutes" in sched:
            return (after or now - timedelta(minutes=1)) + timedelta(minutes=sched["every_minutes"])
        if "cron" in sched:
            local = local_now(after or now, self.settings.get("hours.timezone"))
            nxt = min(Cron(e).next_after(local) for e in sched["cron"])
            if not isinstance(nxt.tzinfo, ZoneInfo):
                # No zone set: the machine's, known only by today's offset. Let the OS apply
                # the offset of the day it runs, or a DST change moves the run by an hour.
                nxt = nxt.replace(tzinfo=None).astimezone()
            return nxt.astimezone(UTC)
        return None  # event-triggered (triage runs after a sync or collect with new items)

    def _set_next(self, job_id: str, when: datetime | None) -> None:
        self.conn.execute(
            "UPDATE jobs SET next_run_at = ? WHERE id = ?", (_iso(when) if when else None, job_id)
        )

    def _ai_model(self, job: dict[str, Any], provider_id: str) -> tuple[str | None, str | None]:
        """(model, effort) for an AI job: config/Jobs page first, else the cheap default
        for high-volume work (Haiku at medium effort), else the CLI's own default."""
        kind = job["kind"]
        if kind == "news" and self.news is not None:
            return self.news.model_for(provider_id, job["model"]), self._effort(kind)
        return job["model"] or default_model(kind, provider_id), self._effort(kind)

    def _effort(self, kind: str) -> str | None:
        raw = self.config.raw
        section = {"collect": raw.get("collector"), "news": raw.get("news")}.get(
            kind, (raw.get("jobs") or {}).get(kind)
        )
        value = section.get("effort") if isinstance(section, dict) else None
        try:
            return check_effort(value, kind) or default_effort(kind)
        except ValueError as exc:
            log.warning("%s; using the default", exc)
            return default_effort(kind)

    def _provider_id(self, job: dict[str, Any]) -> str:
        return str(job["provider"] or self.settings.get("ai.default_provider"))

    def ai_gate(self, trigger: str, provider: str = "", feature: str = "") -> str | None:
        """Reason an AI run must not happen now, or None. Manual runs skip hour windows."""
        if self.settings.get("ai.kill_switch"):
            return "kill_switch"
        if trigger != "manual":
            local = local_now(self.now(), self.settings.get("hours.timezone")).time()
            if in_window(local, self.settings.get("hours.quiet")):
                return "quiet_hours"
            if self.settings.get("hours.working_only") and not in_window(
                local, self.settings.get("hours.working")
            ):
                return "outside_working_hours"
        now = self.now()
        if self.ai_runs_since(now - timedelta(hours=1)) >= self.settings.get(
            "ai.max_runs_per_hour"
        ):
            return "hourly_limit"
        if self.ai_runs_since(now - timedelta(days=1)) >= self.settings.get("ai.max_runs_per_day"):
            return "daily_limit"
        if self.analytics is not None and self.analytics.blocking(provider, feature):
            return "budget"  # a token/$ budget covering this job is used up (on_exceed=pause)
        return None

    # ---------- running ----------

    def launch(
        self, job_id: str, trigger: str, *, only: list[str] | None = None
    ) -> asyncio.Task[dict[str, Any]] | None:
        """Start a job unless it's already running (single-flight). `only`: for collect,
        run just these source ids (Test now)."""
        if job_id in self._running:
            return None
        task = asyncio.create_task(self.run_job(job_id, trigger, only=only))
        self._running[job_id] = task
        task.add_done_callback(lambda _: self._running.pop(job_id, None))
        return task

    async def run_now(self, job_id: str) -> dict[str, Any] | None:
        task = self.launch(job_id, "manual")
        return await task if task else None

    async def run_job(
        self, job_id: str, trigger: str, *, chain: bool = True, only: list[str] | None = None
    ) -> dict[str, Any]:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        started = self.now()
        is_ai = job["kind"] in AI_KINDS
        provider_id = self._provider_id(job) if is_ai else None
        run_model, run_effort = self._ai_model(job, str(provider_id)) if is_ai else (None, None)
        cur = self.conn.execute(
            "INSERT INTO job_runs (job_id, started_at, status, provider, model)"
            " VALUES (?, ?, 'running', ?, ?)",
            (job_id, _iso(started), provider_id, run_model),
        )
        run_id = cur.lastrowid
        assert run_id is not None
        await self._publish(run_id)

        status, error, items_in, items_out = "ok", None, 0, 0
        usage: list[Usage] = []
        follow_up: str | None = None
        retry_after: float | None = None
        acquired = False
        try:
            if job["kind"] == "news":
                if self.news is None:
                    status = "skipped_disabled"
                else:
                    status, error, items_in, items_out = await self._run_news(
                        job, trigger, str(provider_id), run_id, usage
                    )
            elif is_ai:
                reason = self.ai_gate(trigger, str(provider_id), job["kind"])
                if reason is None:
                    await self._acquire_ai()
                    acquired = True
                    reason = "kill_switch" if self.settings.get("ai.kill_switch") else None
                if reason:
                    status = f"skipped_{reason}"
                else:
                    provider = self.providers.get(str(provider_id))
                    if provider is None:
                        raise ProviderError("unavailable", f"unknown provider {provider_id}")
                    ctx = BrainContext(
                        self.conn,
                        self.settings,
                        provider,
                        run_model,
                        self.profile(),
                        feature=job["kind"],
                        job_run_id=run_id,
                        usage=usage,
                        clock=self.now,
                        pricing=self.analytics.pricing if self.analytics else None,
                        effort=run_effort,
                    )
                    if job["kind"] == "triage":
                        t = await run_triage(ctx)
                        items_in, items_out = t.items_in, len(t.annotated_ids)
                        await self._publish_triage(t.annotated_ids, t.task_ids)
                        if t.pending and t.annotated_ids:
                            follow_up = "triage"  # next batch; still bounded by run limits
                    elif job["kind"] == "collect":
                        status, error, items_in, items_out = await self._run_collect(ctx, only)
                        if items_out:
                            follow_up = "triage"  # rules, plus anything the agent left unjudged
                    else:
                        d = await run_digest(ctx)
                        items_in, items_out = d.items_in, 1 if d.digest_id else 0
                        if d.digest_id:
                            await self.broadcast("digest.created", latest_digest(self.conn))
            else:
                connector = self.connectors[job["kind"].split(":", 1)[1]]
                if not store.connector_enabled(self.conn, connector.id):
                    status = "skipped_disabled"
                elif job["schedule"].get("working_hours_only") and trigger == "schedule":
                    local = local_now(self.now(), self.settings.get("hours.timezone")).time()
                    if not in_window(local, self.settings.get("hours.working")):
                        status = "skipped_outside_working_hours"
                if status == "ok":
                    outcome = await sync_connector(self.conn, connector)
                    items_out = len(outcome.changed_ids)
                    if outcome.health.state != "ok":
                        status, error = "error", f"{outcome.health.state}: {outcome.health.message}"
                    ruled, rule_tasks = apply_rules(self.conn, outcome.changed_ids)  # no model
                    await self._publish_sync(outcome.changed_ids)
                    await self._publish_triage([], rule_tasks)
                    if set(outcome.changed_ids) - set(ruled):
                        follow_up = "triage"  # only what still needs judgment
        except asyncio.CancelledError:
            status, error = "cancelled", "stopped by the AI kill switch"
        except ProviderError as exc:
            status = "rate_limited" if exc.kind == "rate_limited" else "error"
            error, retry_after = f"{exc.kind}: {exc}", exc.retry_after_s
        except Exception as exc:  # recorded and shown on the Jobs page, never swallowed
            log.exception("job %s failed", job_id)
            status, error = "error", f"{type(exc).__name__}: {exc}"
        finally:
            if acquired:
                await self._release_ai()

        finished = self.now()
        next_run: datetime | None = None
        test_run = only is not None  # one source, on demand: no backoff, schedule untouched
        if status in ("error", "rate_limited") and not test_run:
            n = self._failures.get(job_id, 0) + 1
            self._failures[job_id] = n
            delay = retry_after or min(BACKOFF_BASE_S * 2 ** (n - 1), BACKOFF_CAP_S)
            next_run = finished + timedelta(seconds=delay)
        elif not test_run:
            self._failures.pop(job_id, None)
            next_run = self._next_run(job, finished)
        self.conn.execute(
            "UPDATE job_runs SET finished_at=?, status=?, items_in=?, items_out=?, usage=?,"
            " error=? WHERE id=?",
            (_iso(finished), status, items_in, items_out, _usage_json(usage), error, run_id),
        )
        self.conn.execute("UPDATE jobs SET last_run_at = ? WHERE id = ?", (_iso(finished), job_id))
        scheduled = "every_minutes" in job["schedule"] or "cron" in job["schedule"]
        if not test_run and (scheduled or status in ("error", "rate_limited")):
            self._set_next(job_id, next_run)
        if is_ai and usage:  # every AI run is audited (counts only, no content)
            self.conn.execute(
                "INSERT INTO audit (at, actor, action, target, detail) VALUES (?, 'job', ?, ?, ?)",
                (
                    utcnow(),
                    f"ai.{job['kind']}",
                    job_id,
                    json.dumps({"run_id": run_id, "status": status, "provider": provider_id}),
                ),
            )
            if self.analytics is not None:
                await self.analytics.after_usage([_iso(started)])
        await self._publish(run_id)
        if chain and follow_up:
            nxt = self.get_job(follow_up)
            if nxt and nxt["enabled"]:
                self.launch(follow_up, "chained")
        return self.list_runs(ids=[run_id])[0]

    async def _run_news(
        self,
        job: dict[str, Any],
        trigger: str,
        provider_id: str,
        run_id: int,
        usage: list[Usage],
    ) -> tuple[str, str | None, int, int]:
        """Collect (plain HTTP, always), then filter with AI when the gate allows.

        Returns (status, note, new posts, posts kept). Posts the gate holds back stay
        pending and are filtered on a later run.
        """
        assert self.news is not None
        news = self.news
        collected = await news.collect()
        await self._publish_news()
        if collected.all_failed:
            name, msg = next(iter(collected.failing.items()))
            return "error", f"every source failed (first: {name}: {msg})", 0, 0
        notes = [f"{name}: {msg}" for name, msg in collected.failing.items()]
        status, kept = "ok", 0
        if news.pending_count():
            reason = self.ai_gate(trigger, provider_id, "news")
            acquired = False
            try:
                if reason is None:
                    await self._acquire_ai()
                    acquired = True
                    reason = "kill_switch" if self.settings.get("ai.kill_switch") else None
                if reason:
                    status = f"skipped_{reason}"
                    notes.insert(0, f"{news.pending_count()} new post(s) wait for the AI filter")
                else:
                    provider = self.providers.get(provider_id)
                    if provider is None:
                        raise ProviderError("unavailable", f"unknown provider {provider_id}")
                    ctx = BrainContext(
                        self.conn,
                        self.settings,
                        provider,
                        news.model_for(provider_id, job["model"]),
                        "",
                        feature="news",
                        job_run_id=run_id,
                        usage=usage,
                        clock=self.now,
                        pricing=self.analytics.pricing if self.analytics else None,
                        effort=self._effort("news"),
                    )
                    kept = (await run_news_filter(ctx, news)).kept
            finally:
                if acquired:
                    await self._release_ai()
            await self._publish_news()
        news.prune()
        return status, "; ".join(notes) or None, collected.new, kept

    async def _run_collect(
        self, ctx: BrainContext, only: list[str] | None = None
    ) -> tuple[str, str | None, int, int]:
        """One agent run over every enabled collector source (or just `only`). Returns
        (status, note, items the agent returned, items new or changed)."""
        c = self.collector
        sources = [s for s in (c.sources if c else []) if store.connector_enabled(self.conn, s.id)]
        if only is not None:
            sources = [s for s in sources if s.id in only]
        if c is None or not sources:
            return "skipped_disabled", None, 0, 0
        try:
            out = await run_collect(
                ctx,
                c,
                sources,
                mcp_config=self.config.data_dir / "mcp.json",
            )
        finally:
            await self.broadcast("connectors.updated", store.list_connectors(self.conn))
        await self._publish_sync(out.changed_ids)
        await self._publish_triage([], out.task_ids)
        failed = [
            f"{sid.removeprefix(COLLECTOR_PREFIX)}: {h.state}"
            + (f" ({h.message})" if h.message else "")
            for sid, h in out.health.items()
            if h.state != "ok"
        ]
        if out.me and not self.config.demo:
            added = profile.save_me(self.config.data_dir / profile.FILE, out.me)
            if added:
                out.notes.append(f"profile.md: added {', '.join(added)}")
        note = "; ".join(failed + out.notes) or None
        # One source failing doesn't fail the run: the others were read.
        status = "error" if out.all_failed else "partial" if failed else "ok"
        return status, note, out.items_in, len(out.changed_ids)

    async def _publish_news(self) -> None:
        if self.news is not None:
            await self.broadcast("news.updated", self.news.public())

    async def _acquire_ai(self) -> None:
        async with self._ai_cond:
            await self._ai_cond.wait_for(
                lambda: self._ai_running < max(1, int(self.settings.get("ai.max_concurrent")))
            )
            self._ai_running += 1

    async def _release_ai(self) -> None:
        async with self._ai_cond:
            self._ai_running -= 1
            self._ai_cond.notify_all()

    def stop_ai(self) -> int:
        """Kill switch: cancel in-flight AI jobs (their CLI processes are killed too)."""
        n = 0
        for job_id, task in list(self._running.items()):
            job = self.get_job(job_id)
            if job and job["kind"] in AI_KINDS and not task.done():
                task.cancel()
                n += 1
        return n

    # ---------- loop ----------

    async def tick(self) -> None:
        now = self.now()
        for job in self.list_jobs():
            due = _parse(job["next_run_at"])
            if not job["enabled"] or due is None or due > now:
                continue
            if job["kind"].startswith("sync:") and not store.connector_enabled(
                self.conn, job["kind"].split(":", 1)[1]
            ):
                continue  # don't fill the run log with skips for a connector that's off
            self.launch(job["id"], "schedule")

    def start(self) -> None:
        async def loop() -> None:
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.exception("scheduler tick failed")
                await asyncio.sleep(TICK_S)

        self._loop_task = asyncio.create_task(loop())

    async def stop(self) -> None:
        tasks = [t for t in (self._loop_task, *self._running.values()) if t]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    # ---------- events ----------

    async def _publish(self, run_id: int) -> None:
        await self.broadcast(
            "jobs.updated", {"jobs": self.list_jobs(), "runs": self.list_runs(ids=[run_id])}
        )

    async def _publish_sync(self, changed: list[int]) -> None:
        # Resolved upstream (merged, read, ended) is a change too: send it so open tabs drop it.
        if changed:
            rows = store.list_items(self.conn, ids=changed, include_done=True)
            await self.broadcast("items.upserted", rows)
        await self.broadcast("connectors.updated", store.list_connectors(self.conn))

    async def _publish_triage(self, item_ids: list[int], task_ids: list[int]) -> None:
        if item_ids:
            rows = store.list_items(self.conn, ids=item_ids, include_done=True)
            await self.broadcast("items.upserted", rows)
        if task_ids:
            await self.broadcast("tasks.upserted", tasks.list_tasks(self.conn, ids=task_ids))


def _usage_json(usage: list[Usage]) -> str | None:
    if not usage:
        return None
    costs = [u.cost_usd for u in usage if u.cost_usd is not None]
    return json.dumps(
        {
            "attempts": len(usage),
            "input_tokens": sum(u.input_tokens for u in usage),
            "output_tokens": sum(u.output_tokens for u in usage),
            "cache_write_tokens": sum(u.cache_write_tokens for u in usage),
            "cache_read_tokens": sum(u.cache_read_tokens for u in usage),
            "total_tokens": sum(u.total_tokens for u in usage),
            "cost_usd": sum(costs) if costs else None,
            "estimated": any(u.estimated for u in usage),
        }
    )
