"""Analytics service: transcript ingestion loop, rollups, budgets/alerts, retention."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..brain.providers.base import Usage
from ..settings import Config, RuntimeSettings
from .budgets import blocking_budget, evaluate, parse_budgets, status
from .collector import record_usage
from .pricing import Pricing
from .report import spend_summary
from .rollup import local_date, rebuild_days, rebuild_for_events
from .transcripts import TranscriptIngestor

log = logging.getLogger("homebase.analytics")
Broadcast = Callable[[str, Any], Awaitable[int]]
INGEST_EVERY_S = 60
RETENTION_EVERY_S = 24 * 3600
RETENTION_DEFAULTS = {
    "raw_body_days": 14,
    "annotations_days": 90,
    "audit_days": 180,
    "usage_events_days": 90,
    "job_runs_days": 90,
}


class AnalyticsService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        settings: RuntimeSettings,
        broadcast: Broadcast,
        *,
        home: Path | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.conn = conn
        self.config = config
        self.settings = settings
        self.broadcast = broadcast
        self.now = now
        cfg = config.raw.get("analytics", {})
        self.pricing = Pricing.in_data_dir(config.data_dir)
        self.budgets, self.budget_errors = parse_budgets(config.raw.get("budgets"))
        self.track_agents = bool(cfg.get("track_agent_sessions", True)) and not config.demo
        self.ingestor = TranscriptIngestor(
            config.db_path,
            self.pricing,
            home=home,
            backfill_days=int(cfg.get("backfill_days", 30)),
            now=now,
        )
        self.retention = {**RETENTION_DEFAULTS, **config.raw.get("retention", {})}
        self.rate_limits: dict[str, Any] = {}
        self.last_ingest: str | None = None
        self.ingest_error: str | None = None
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def tz(self) -> str:
        return str(self.settings.get("hours.timezone") or "")

    # ---------- budgets ----------

    def budget_statuses(self) -> list[dict[str, Any]]:
        return [status(self.conn, b, self.now(), self.tz) for b in self.budgets]

    def blocking(self, provider: str, feature: str) -> dict[str, Any] | None:
        return blocking_budget(
            self.conn, self.budgets, provider=provider, feature=feature, now=self.now(), tz=self.tz
        )

    # ---------- updates ----------

    def spend(self) -> dict[str, Any]:
        return spend_summary(self.conn, tz=self.tz, now=self.now(), budgets=self.budget_statuses())

    async def after_usage(self, event_times: list[str]) -> None:
        """New usage landed: refresh rollups, check budgets, tell the UI."""
        if event_times:
            rebuild_for_events(self.conn, event_times, self.tz)
        _, alerts = evaluate(self.conn, self.budgets, self.now(), self.tz)
        for a in alerts:
            await self.broadcast("budget.alert", a)
        await self.broadcast("spend.updated", self.spend())

    async def ingest_once(self) -> int:
        if not self.track_agents:
            return 0
        try:
            result = await asyncio.to_thread(self.ingestor.run)
            self.ingest_error = None
        except Exception as exc:  # shown on the Analytics page, never silent
            log.exception("transcript ingestion failed")
            self.ingest_error = f"{type(exc).__name__}: {exc}"
            return 0
        self.last_ingest = self.now().isoformat(timespec="seconds")
        if result.rate_limits:
            self.rate_limits.update(result.rate_limits)
        if result.events:
            await self.after_usage(result.event_times)
        return result.events

    # ---------- retention ----------

    def run_retention(self) -> dict[str, int]:
        now = self.now()

        def cutoff(key: str) -> str:
            return (now - timedelta(days=int(self.retention[key]))).isoformat(timespec="seconds")

        out = {}
        out["bodies"] = self.conn.execute(
            "UPDATE items SET body = '', raw = '{}' WHERE received_at < ? AND body != ''",
            (cutoff("raw_body_days"),),
        ).rowcount
        out["annotations"] = self.conn.execute(
            "DELETE FROM annotations WHERE created_at < ?", (cutoff("annotations_days"),)
        ).rowcount
        out["tasks"] = self.conn.execute(
            "DELETE FROM tasks WHERE status IN ('done', 'dismissed') AND updated_at < ?",
            (cutoff("annotations_days"),),
        ).rowcount
        out["audit"] = self.conn.execute(
            "DELETE FROM audit WHERE at < ?", (cutoff("audit_days"),)
        ).rowcount
        out["usage_events"] = self.conn.execute(  # usage_daily is kept forever
            "DELETE FROM usage_events WHERE at < ?", (cutoff("usage_events_days"),)
        ).rowcount
        out["job_runs"] = self.conn.execute(
            "DELETE FROM job_runs WHERE started_at < ?", (cutoff("job_runs_days"),)
        ).rowcount
        return out

    # ---------- loop ----------

    def start(self) -> None:
        async def ingest_loop() -> None:
            while True:
                await self.ingest_once()
                await asyncio.sleep(INGEST_EVERY_S)

        async def retention_loop() -> None:
            while True:
                try:
                    self.run_retention()
                except Exception:
                    log.exception("retention failed")
                await asyncio.sleep(RETENTION_EVERY_S)

        self._tasks = [asyncio.create_task(ingest_loop()), asyncio.create_task(retention_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t

    def public(self) -> dict[str, Any]:
        return {
            "pricing": self.pricing.public(),
            "budgets": self.budget_statuses(),
            "budget_errors": self.budget_errors,
            "rate_limits": self.rate_limits,
            "tracking_agents": self.track_agents,
            "last_ingest": self.last_ingest,
            "ingest_error": self.ingest_error,
        }

    # ---------- demo ----------

    def seed_demo(self) -> None:
        """30 days of plausible usage so the Spend card and Analytics page have data."""
        rng = random.Random(7)
        now = self.now()
        sessions = [
            ("claude_code", "claude-opus-5-5", "C:/code/acme-api"),
            ("claude_code", "claude-sonnet-5-5", "C:/code/acme-web"),
            ("codex", "gpt-6.1", "C:/code/infra"),
        ]
        days: set[str] = set()
        self.conn.execute("BEGIN")  # one transaction: ~2k inserts, one sync
        for d in range(30, -1, -1):
            day = now - timedelta(days=d)
            weekday = day.weekday() < 5
            for s_i, (provider, model, project) in enumerate(sessions):
                if not weekday and rng.random() < 0.7:
                    continue
                for n in range(rng.randint(8, 40) if weekday else rng.randint(0, 8)):
                    at = day.replace(hour=rng.randint(8, 18), minute=rng.randint(0, 59))
                    if at > now:
                        continue
                    u = Usage(
                        input_tokens=rng.randint(5, 3000),
                        output_tokens=rng.randint(200, 4000),
                        cache_write_tokens=rng.randint(0, 6000),
                        cache_read_tokens=rng.randint(20_000, 160_000),
                    )
                    record_usage(
                        self.conn,
                        u,
                        origin="agent_session",
                        feature="agent",
                        provider=provider,
                        model=model,
                        agent_session_id=f"demo-{s_i}-{d // 3}",
                        project_path=project,
                        dedupe_key=f"demo:{d}:{s_i}:{n}",
                        at=at.isoformat(timespec="seconds"),
                        pricing=self.pricing,
                    )
                    days.add(local_date(at.isoformat(), self.tz))
            for feature, count, size in (("triage", rng.randint(2, 6), 6000), ("digest", 2, 4000)):
                for n in range(count if weekday else 0):
                    at = day.replace(hour=8 + 2 * n, minute=30)
                    if at > now:
                        continue
                    u = Usage(
                        input_tokens=rng.randint(size // 2, size),
                        output_tokens=rng.randint(300, 1500),
                        estimated=True,
                    )
                    record_usage(
                        self.conn,
                        u,
                        origin="homebase",
                        feature=feature,
                        provider="fake",
                        model="fake",
                        dedupe_key=f"demo-hb:{d}:{feature}:{n}",
                        at=at.isoformat(timespec="seconds"),
                    )
                    days.add(local_date(at.isoformat(), self.tz))
        rebuild_days(self.conn, days, self.tz)
        self.conn.execute("COMMIT")
