from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from homebase import store
from homebase.brain.providers.base import ProviderError, ProviderResult, Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.connectors.demo import DemoConnector
from homebase.db import open_db
from homebase.scheduler import Scheduler
from homebase.settings import RuntimeSettings, load_config

MONDAY_NOON = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


async def _noop(_: str, __: Any) -> int:
    return 0


def make(tmp_path: Path, provider: Any = None, clock: Clock | None = None) -> Scheduler:
    config = load_config(tmp_path, demo=True)
    conn = open_db(config.db_path)
    settings = RuntimeSettings(conn, config)
    settings.set("hours.timezone", "UTC")
    store.ensure_connector(conn, "demo")
    s = Scheduler(
        conn,
        config,
        settings,
        [DemoConnector()],
        {"fake": provider or FakeProvider()},
        _noop,
        profile=lambda: "",
        now=clock or Clock(MONDAY_NOON),
    )
    s.seed_jobs()
    return s


def run(s: Scheduler, job: str, trigger: str = "schedule", chain: bool = False) -> dict[str, Any]:
    return asyncio.run(s.run_job(job, trigger, chain=chain))


def test_seeded_jobs_and_digest_schedule(tmp_path: Path) -> None:
    s = make(tmp_path)
    ids = {j["id"] for j in s.list_jobs()}
    assert ids == {"sync:demo", "triage", "digest"}
    digest = s.get_job("digest")
    assert digest and digest["next_run_at"] == "2026-12-07T13:00:00+00:00"
    assert s.get_job("triage")["next_run_at"] is None  # type: ignore[index]  # after-sync only


def test_kill_switch_blocks_ai(tmp_path: Path) -> None:
    p = FakeProvider()
    s = make(tmp_path, p)
    run(s, "sync:demo")
    s.settings.set("ai.kill_switch", True)
    for trigger in ("schedule", "manual"):
        assert run(s, "triage", trigger)["status"] == "skipped_kill_switch"
    assert p.calls == 0


def test_quiet_hours_skip_scheduled_but_not_manual(tmp_path: Path) -> None:
    s = make(tmp_path, clock=Clock(MONDAY_NOON.replace(hour=20)))
    run(s, "sync:demo")
    assert run(s, "triage")["status"] == "skipped_quiet_hours"
    assert run(s, "triage", "manual")["status"] == "ok"


def test_working_hours_only(tmp_path: Path) -> None:
    s = make(tmp_path, clock=Clock(MONDAY_NOON.replace(hour=7)))
    s.settings.set("hours.quiet", "")
    s.settings.set("hours.working_only", True)
    run(s, "sync:demo")
    assert run(s, "triage")["status"] == "skipped_outside_working_hours"


def test_hourly_and_daily_run_limits(tmp_path: Path) -> None:
    clock = Clock(MONDAY_NOON)
    p = FakeProvider()
    s = make(tmp_path, p, clock)
    s.settings.set("triage.batch_size", 1)
    s.settings.set("ai.max_runs_per_hour", 2)
    run(s, "sync:demo")
    assert [run(s, "triage")["status"] for _ in range(3)] == ["ok", "ok", "skipped_hourly_limit"]
    clock.t += timedelta(hours=1, minutes=1)
    s.settings.set("ai.max_runs_per_day", 3)
    assert [run(s, "triage")["status"] for _ in range(2)] == ["ok", "skipped_daily_limit"]
    assert p.calls == 3


def test_error_backoff_doubles_and_resets(tmp_path: Path) -> None:
    clock = Clock(MONDAY_NOON)
    p = FakeProvider(fail_with=ProviderError("rate_limited", "429"))
    s = make(tmp_path, p, clock)
    run(s, "sync:demo")
    r1 = run(s, "triage")
    assert r1["status"] == "rate_limited"
    assert s.get_job("triage")["next_run_at"] == "2026-12-07T12:01:00+00:00"  # type: ignore[index]
    run(s, "triage")
    assert s.get_job("triage")["next_run_at"] == "2026-12-07T12:02:00+00:00"  # type: ignore[index]
    p._fail_with = None
    assert run(s, "triage")["status"] == "ok"
    assert s._failures == {}


def test_sync_chains_triage(tmp_path: Path) -> None:
    p = FakeProvider()
    s = make(tmp_path, p)

    async def go() -> None:
        await s.run_job("sync:demo", "schedule", chain=True)
        while s._running:
            await asyncio.gather(*s._running.values())

    asyncio.run(go())
    statuses = [r["status"] for r in s.list_runs() if r["job_id"] == "triage"]
    assert statuses and set(statuses) == {"ok"} and p.calls >= 1


class Slow(FakeProvider):
    async def run(self, prompt: str, **kw: Any) -> ProviderResult:  # type: ignore[override]
        await asyncio.sleep(30)
        raise AssertionError("should have been cancelled")


def test_single_flight_and_kill_switch_cancels_in_flight(tmp_path: Path) -> None:
    s = make(tmp_path, Slow())
    run(s, "sync:demo")

    async def go() -> dict[str, Any]:
        t = s.launch("triage", "manual")
        assert t is not None
        await asyncio.sleep(0.05)
        assert s.launch("triage", "manual") is None  # never overlaps itself
        s.settings.set("ai.kill_switch", True)
        assert s.stop_ai() == 1
        return await t

    result = asyncio.run(go())
    assert result["status"] == "cancelled"


def test_max_concurrent_serializes_ai(tmp_path: Path) -> None:
    active, peak = 0, 0

    class Tracking(FakeProvider):
        async def run(self, prompt: str, **kw: Any) -> ProviderResult:  # type: ignore[override]
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return await super().run(prompt, **kw)

    s = make(tmp_path, Tracking())
    run(s, "sync:demo")

    async def go() -> None:
        await asyncio.gather(
            s.run_job("triage", "manual", chain=False), s.run_job("digest", "manual", chain=False)
        )

    asyncio.run(go())
    assert peak == 1


def test_tick_launches_due_jobs(tmp_path: Path) -> None:
    clock = Clock(MONDAY_NOON)
    s = make(tmp_path, clock=clock)
    clock.t = MONDAY_NOON + timedelta(hours=1, minutes=1)  # past 13:00 digest

    async def go() -> None:
        await s.tick()
        await asyncio.gather(*s._running.values())

    asyncio.run(go())
    assert {r["job_id"] for r in s.list_runs()} >= {"digest", "sync:demo"}


def test_usage_json_recorded_on_run(tmp_path: Path) -> None:
    s = make(tmp_path)
    run(s, "sync:demo")
    r = run(s, "triage", "manual")
    assert r["usage"]["total_tokens"] > 0 and r["usage"]["estimated"] is True
    assert r["provider"] == "fake"


@pytest.mark.parametrize(
    "bad",
    [
        {"ai.max_runs_per_hour": -1},
        {"hours.quiet": "late"},
        {"ai.redact_patterns": ["("]},
        {"nope": 1},
    ],
)
def test_settings_validation(tmp_path: Path, bad: dict[str, Any]) -> None:
    s = make(tmp_path)
    ((k, v),) = bad.items()
    with pytest.raises((ValueError, KeyError)):
        s.settings.set(k, v)


def test_usage_dataclass_total() -> None:
    assert Usage(1, 2, 3, 4).total_tokens == 10
