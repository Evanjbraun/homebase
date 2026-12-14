"""Agent sessions: periodic detection + transcript enrichment, persisted and broadcast.

Runs on its own short interval rather than as a scheduler job, so the Jobs run log
isn't flooded with a row every few seconds. Only state changes are broadcast.

Process -> transcript matching:
- exact when the command line carries a session id (`--resume <id>`, `codex resume <id>`);
- otherwise by working directory and time: each process gets the most recently written
  unclaimed transcript in its folder that was written after the process started. When
  several sessions share a folder this is a best guess, and it is labelled as such.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..db import utcnow
from .detect import DetectedSession, scan
from .pty_session import TerminalManager
from .transcripts import (
    TranscriptSummary,
    claude_candidates,
    codex_cwd,
    codex_recent_files,
    same_dir,
    summarize_claude,
    summarize_codex,
)

log = logging.getLogger("homebase.agents")
Broadcast = Callable[[str, Any], Awaitable[int]]
MATCH_SLACK_S = 60
STATUS_ORDER = {"awaiting_input": 0, "working": 1, "idle": 2, "unknown": 3}


@dataclass
class AgentView:
    id: str
    provider: str
    tier: str  # detected | managed
    pid: int | None
    cwd: str | None
    project: str | None
    parent_app: str | None
    started_at: str | None
    status: str
    title: str | None = None
    last_prompt: str | None = None
    last_message: str | None = None
    last_activity: str | None = None
    model: str | None = None
    transcript: str | None = None
    session_ref: str | None = None
    match: str | None = None  # exact | folder+time | None
    waiting_reason: str | None = None


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None


def _project(cwd: str | None) -> str | None:
    return Path(cwd).name if cwd else None


def match_transcripts(
    sessions: list[DetectedSession],
    home: Path,
    now: datetime,
    codex_cwd_cache: dict[str, str | None] | None = None,
) -> dict[str, tuple[TranscriptSummary, str]]:
    """Return {session.id: (summary, match_kind)}."""
    cache = codex_cwd_cache if codex_cwd_cache is not None else {}
    out: dict[str, tuple[TranscriptSummary, str]] = {}
    claimed: set[Path] = set()
    codex_files: list[Path] | None = None

    # Exact matches first, then newest processes pick first among the rest.
    ordered = sorted(sessions, key=lambda s: (s.session_ref is None, -s.started_at.timestamp()))
    for s in ordered:
        if not s.cwd:
            continue
        if s.provider == "claude_code":
            cands = claude_candidates(home, s.cwd)
        else:
            if codex_files is None:
                codex_files = codex_recent_files(home, now)
            cands = []
            for f in codex_files:
                key = str(f)
                if key not in cache:
                    cache[key] = codex_cwd(f)
                if same_dir(cache[key], s.cwd):
                    cands.append(f)
        pick, kind = None, "folder+time"
        if s.session_ref:
            pick = next((f for f in cands if s.session_ref in f.name), None)
            kind = "exact"
        if pick is None:
            floor = s.started_at.timestamp() - MATCH_SLACK_S
            pick = next((f for f in cands if f not in claimed and f.stat().st_mtime >= floor), None)
            kind = "folder+time"
        if pick is None:
            continue
        claimed.add(pick)
        try:
            summary = (summarize_claude if s.provider == "claude_code" else summarize_codex)(
                pick, now
            )
        except OSError:
            continue
        out[s.id] = (summary, kind)
    return out


def build_views(
    sessions: list[DetectedSession],
    matches: dict[str, tuple[TranscriptSummary, str]],
) -> list[AgentView]:
    views = []
    for s in sessions:
        summary, kind = matches.get(s.id, (None, None))
        views.append(
            AgentView(
                id=s.id,
                provider=s.provider,
                tier="detected",
                pid=s.pid,
                cwd=s.cwd,
                project=_project(s.cwd),
                parent_app=s.parent_app,
                started_at=_iso(s.started_at),
                status=summary.status if summary else "unknown",
                title=summary.title if summary else None,
                last_prompt=summary.last_prompt if summary else None,
                last_message=summary.last_message if summary else None,
                last_activity=_iso(summary.last_activity) if summary else None,
                model=summary.model if summary else None,
                transcript=summary.path if summary else None,
                session_ref=s.session_ref or (summary.session_id if summary else None),
                match=kind,
                waiting_reason=summary.waiting_reason if summary else None,
            )
        )
    views.sort(key=lambda v: (STATUS_ORDER.get(v.status, 9), v.started_at or ""))
    return views


READY_IDLE_AFTER_S = 30 * 60


def managed_views(
    pseudo: list[DetectedSession],
    managed: list[dict[str, Any]],
    matches: dict[str, tuple[TranscriptSummary, str]],
) -> list[AgentView]:
    """Managed sessions: status from live PTY activity, details from the transcript."""
    views = []
    for ps, m in zip(pseudo, managed, strict=True):
        v = build_views([ps], matches)[0]
        v.id, v.tier, v.parent_app = m["id"], "managed", "Homebase"
        st = m["status"]
        if st == "ready":  # quiet at its prompt: your turn, until it's been a long while
            st = "awaiting_input" if m["idle_s"] < READY_IDLE_AFTER_S else "idle"
            v.waiting_reason = "at its prompt" if st == "awaiting_input" else None
        elif st == "awaiting_input":
            v.waiting_reason = "showing a prompt"
        else:
            v.waiting_reason = None
        v.status = st
        views.append(v)
    return views


def demo_views(now: datetime) -> list[AgentView]:
    def ago(minutes: float) -> str:
        return _iso(now - timedelta(minutes=minutes)) or ""

    return [
        AgentView(
            "demo:1",
            "claude_code",
            "detected",
            41200,
            "C:/code/acme-api",
            "acme-api",
            "Windows Terminal",
            ago(95),
            "awaiting_input",
            "Add token-bucket rate limiter",
            "Add a rate limiter to the public gateway and write tests",
            "Done. 14 tests pass. Want me to also add per-route overrides?",
            ago(3),
            "claude-opus-5-5",
            None,
            "demo-session-1",
            "exact",
            "finished its turn",
        ),
        AgentView(
            "demo:2",
            "codex",
            "detected",
            41388,
            "C:/code/acme-web",
            "acme-web",
            "VS Code",
            ago(40),
            "working",
            None,
            "Fix the failing e2e-chrome check on the auth migration branch",
            None,
            ago(0.2),
            "gpt-6.1",
            None,
            "demo-session-2",
            "folder+time",
            None,
        ),
        AgentView(
            "demo:3",
            "claude_code",
            "detected",
            39004,
            "C:/code/infra",
            "infra",
            "Windows Terminal",
            ago(300),
            "idle",
            "Investigate staging IAM role",
            "Why did the staging deploy role lose s3:PutObject?",
            "The policy was replaced by Terraform run #812; diff attached.",
            ago(120),
            "claude-sonnet-5-5",
            None,
            "demo-session-3",
            "folder+time",
            None,
        ),
    ]


class AgentService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        broadcast: Broadcast,
        *,
        home: Path | None = None,
        demo: bool = False,
        scanner: Callable[[], list[DetectedSession]] = scan,
        interval_s: float = 10,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        terminals: TerminalManager | None = None,
        detect: bool = True,
    ) -> None:
        self.terminals = terminals
        self.detect = detect  # False: only managed sessions, no process/transcript scan
        self._managed_status: dict[str, str] = {}
        self._status_task: asyncio.Task[None] | None = None
        self.conn = conn
        self.broadcast = broadcast
        self.home = home or Path.home()
        self.demo = demo
        self.scanner = scanner
        self.interval_s = interval_s
        self.now = now
        self.views: list[AgentView] = []
        self.error: str | None = None
        self._codex_cwds: dict[str, str | None] = {}
        self._task: asyncio.Task[None] | None = None

    def as_dicts(self) -> list[dict[str, Any]]:
        return [asdict(v) for v in self.views]

    def get(self, agent_id: str) -> dict[str, Any] | None:
        return next((asdict(v) for v in self.views if v.id == agent_id), None)

    def _managed_snapshot(self) -> list[dict[str, Any]]:
        """Managed sessions as plain data (taken on the loop thread)."""
        if self.terminals is None:
            return []
        now = self.now()
        out = []
        for s in self.terminals.sessions.values():
            if s.ended_at is not None and (now - s.ended_at).total_seconds() > 600:
                continue  # exited more than 10 minutes ago: drop from the list
            out.append(
                {
                    "id": s.id,
                    "provider": s.provider,
                    "pid": s.pid,
                    "cmdline": s.cmdline,
                    "cwd": s.cwd,
                    "started_at": s.started_at,
                    "session_ref": s.session_ref,
                    "status": s.tracker.status,
                    "idle_s": s.tracker.idle_seconds,
                }
            )
        return out

    def _collect(self, managed: list[dict[str, Any]]) -> list[AgentView]:
        """Blocking work (process table + file reads); runs in a worker thread."""
        now = self.now()
        if self.demo and not managed:
            return demo_views(now)
        live_pids = {m["pid"] for m in managed if m["status"] != "exited"}
        scan_now = self.detect and not self.demo
        sessions = [s for s in self.scanner() if s.pid not in live_pids] if scan_now else []
        pseudo = [
            DetectedSession(
                m["provider"],
                m["pid"],
                m["cmdline"],
                m["cwd"],
                m["started_at"],
                "Homebase",
                m["session_ref"],
            )
            for m in managed
        ]
        matches = (
            match_transcripts(sessions + pseudo, self.home, now, self._codex_cwds)
            if self.detect
            else {}
        )
        views = build_views(sessions, matches) + managed_views(pseudo, managed, matches)
        if self.demo:
            views += demo_views(now)
        views.sort(key=lambda v: (STATUS_ORDER.get(v.status, 9), v.started_at or ""))
        return views

    def _persist(self, views: list[AgentView]) -> None:
        now = utcnow()
        live = {v.id for v in views}
        for v in views:
            self.conn.execute(
                "INSERT INTO agent_sessions (id, provider, tier, pid, cmdline, cwd, session_ref,"
                " status, title, started_at, last_activity_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET status=excluded.status, title=excluded.title,"
                " session_ref=excluded.session_ref, last_activity_at=excluded.last_activity_at,"
                " cwd=excluded.cwd, ended_at=NULL",
                (
                    v.id,
                    v.provider,
                    v.tier,
                    v.pid,
                    None,
                    v.cwd,
                    v.session_ref,
                    v.status,
                    v.title,
                    v.started_at,
                    v.last_activity,
                ),
            )
        for (sid,) in self.conn.execute(
            "SELECT id FROM agent_sessions WHERE tier = 'detected' AND ended_at IS NULL"
        ).fetchall():
            if sid not in live:
                self.conn.execute(
                    "UPDATE agent_sessions SET ended_at = ?, status = 'ended' WHERE id = ?",
                    (now, sid),
                )

    async def refresh(self) -> bool:
        """Scan once; broadcast and persist if anything visible changed."""
        try:
            managed = self._managed_snapshot()
            self._managed_status = {m["id"]: m["status"] for m in managed}
            views = await asyncio.to_thread(self._collect, managed)
            self.error = None
        except Exception as exc:  # shown on the Agents page, never silent
            log.exception("agent scan failed")
            self.error = f"{type(exc).__name__}: {exc}"
            return False

        def key(vs: list[AgentView]) -> list[tuple[Any, ...]]:
            return [(v.id, v.status, v.title, v.last_activity, v.last_prompt) for v in vs]

        if key(views) == key(self.views):
            return False
        self.views = views
        if not self.demo:
            self._persist(views)
        await self.broadcast("agents.updated", self.as_dicts())
        return True

    def start(self) -> None:
        async def loop() -> None:
            while True:
                await self.refresh()
                await asyncio.sleep(self.interval_s)

        self._task = asyncio.create_task(loop())
        self.start_status_tick()

    def start_status_tick(self) -> None:
        """Managed sessions change state fast (working -> waiting); check every second."""

        async def tick() -> None:
            while True:
                await asyncio.sleep(1)
                current = {m["id"]: m["status"] for m in self._managed_snapshot()}
                if current != self._managed_status:
                    await self.refresh()

        if self.terminals is not None and self._status_task is None:
            self._status_task = asyncio.create_task(tick())

    async def stop(self) -> None:
        for task in (self._task, self._status_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
