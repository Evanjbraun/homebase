"""Incremental token-usage ingestion from Claude Code and Codex transcripts.

Verified against real transcripts on this machine:
- Claude Code (~/.claude/projects/**/*.jsonl): assistant lines carry message.usage; one
  message id spans several lines with identical usage, so each id is counted once
  (dedupe key cc:<message id>). Cost isn't in the transcript, so it's computed from
  pricing.toml.
- Codex (~/.codex/sessions/**/rollout-*.jsonl): token_count events carry cumulative
  total_token_usage and are re-emitted unchanged (e.g. on rate-limit refreshes). Usage is
  the increase in the cumulative total, keyed cx:<session>:<cumulative total>, so repeats
  add nothing. (Newer rollouts also have token_usage_record lines; they sum to the same
  totals, so they're ignored to avoid double counting.) Codex reports input including
  cached input; we store Anthropic semantics (input excludes cache reads).

Each file is read from its stored byte offset, only up to the last complete line. New
events and the new offset commit in one transaction, so a crash or restart can't double
count. A file that shrank (rotated or truncated) is re-read from 0; dedupe keys make that
safe. First run backfills `backfill_days`.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..brain.providers.base import Usage
from .collector import record_usage
from .pricing import Pricing

FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
HEAD_BYTES = 256  # fingerprint of the file start, to notice rewrites
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass
class IngestResult:
    files_read: int = 0
    events: int = 0
    event_times: list[str] = field(default_factory=list)
    rate_limits: dict[str, Any] = field(default_factory=dict)


def _ts(s: Any) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class TranscriptIngestor:
    def __init__(
        self,
        db_path: Path | str,
        pricing: Pricing,
        *,
        home: Path | None = None,
        backfill_days: int = 30,
        now: Any = None,
    ) -> None:
        self.db_path = db_path
        self.pricing = pricing
        self.home = home or Path.home()
        self.backfill_days = backfill_days
        self.now = now or (lambda: datetime.now(UTC))

    # ---------- discovery ----------

    def discover(self) -> list[tuple[Path, str]]:
        cutoff = (self.now() - timedelta(days=self.backfill_days)).timestamp()
        found: list[tuple[Path, str]] = []
        projects = self.home / ".claude" / "projects"
        if projects.is_dir():
            found += [
                (p, "claude_code") for p in projects.rglob("*.jsonl") if p.stat().st_mtime >= cutoff
            ]
        sessions = self.home / ".codex" / "sessions"
        if sessions.is_dir():
            found += [
                (p, "codex")
                for p in sessions.rglob("rollout-*.jsonl")
                if p.stat().st_mtime >= cutoff
            ]
        return found

    # ---------- run ----------

    def run(self, conn: sqlite3.Connection | None = None) -> IngestResult:
        """One incremental pass. Opens its own connection unless one is given (tests)."""
        from ..db import open_db

        own = conn is None
        c = conn or open_db(self.db_path)
        result = IngestResult()
        try:
            for path, provider in self.discover():
                self._ingest_file(c, path, provider, result)
        finally:
            if own:
                c.close()
        return result

    def _ingest_file(
        self, conn: sqlite3.Connection, path: Path, provider: str, result: IngestResult
    ) -> None:
        key = str(path)
        try:
            st = path.stat()
        except OSError:
            return
        row = conn.execute(
            "SELECT byte_offset, size, mtime, state FROM transcript_offsets WHERE path = ?", (key,)
        ).fetchone()
        offset = row["byte_offset"] if row else 0
        state: dict[str, Any] = json.loads(row["state"]) if row else {}
        if row and st.st_size == offset and row["mtime"] == st.st_mtime:
            return
        with path.open("rb") as f:
            head = hashlib.sha1(f.read(HEAD_BYTES)).hexdigest()
            # Rotated, truncated, or rewritten (a new file can be the same size or bigger):
            # start over from 0. Dedupe keys keep the re-read exact.
            if st.st_size < offset or (state.get("_head") and state["_head"] != head):
                offset, state = 0, {}
            state["_head"] = head
            f.seek(offset)
            data = f.read()
        end = data.rfind(b"\n")
        if end < 0:
            return  # no complete line yet
        chunk, new_offset = data[: end + 1], offset + end + 1
        result.files_read += 1
        cutoff = self.now() - timedelta(days=self.backfill_days)

        conn.execute("BEGIN")
        try:
            lines = chunk.decode("utf-8", "replace").splitlines()
            if provider == "claude_code":
                self._claude(conn, path, lines, cutoff, result)
            else:
                self._codex(conn, path, lines, cutoff, state, result)
            conn.execute(
                "INSERT INTO transcript_offsets (path, provider, byte_offset, size, mtime,"
                " session_ref, state) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(path) DO UPDATE SET byte_offset=excluded.byte_offset,"
                " size=excluded.size, mtime=excluded.mtime, session_ref=excluded.session_ref,"
                " state=excluded.state",
                (
                    key,
                    provider,
                    new_offset,
                    st.st_size,
                    st.st_mtime,
                    state.get("session") or path.stem,
                    json.dumps(state),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _record(
        self,
        conn: sqlite3.Connection,
        result: IngestResult,
        usage: Usage,
        *,
        at: datetime,
        provider: str,
        model: str | None,
        session: str | None,
        project: str | None,
        dedupe: str,
    ) -> None:
        cost = self.pricing.cost(
            model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
        )
        usage.cost_usd, usage.cost_source = cost, "computed" if cost is not None else "none"
        if (
            record_usage(
                conn,
                usage,
                origin="agent_session",
                feature="agent",
                provider=provider,
                model=model,
                agent_session_id=session,
                project_path=project,
                dedupe_key=dedupe,
                at=_iso(at),
            )
            is not None
        ):
            result.events += 1
            result.event_times.append(_iso(at))

    # ---------- Claude Code ----------

    def _claude(
        self,
        conn: sqlite3.Connection,
        path: Path,
        lines: list[str],
        cutoff: datetime,
        result: IngestResult,
    ) -> None:
        for line in lines:
            if '"usage"' not in line:
                continue  # cheap pre-filter: most lines aren't assistant turns
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg = e.get("message") or {}
            u = msg.get("usage")
            if e.get("type") != "assistant" or not u or not msg.get("id"):
                continue
            model = msg.get("model")
            at = _ts(e.get("timestamp"))
            if model == "<synthetic>" or at is None or at < cutoff:
                continue
            details = u.get("output_tokens_details") or {}
            usage = Usage(
                input_tokens=int(u.get("input_tokens") or 0),
                output_tokens=int(u.get("output_tokens") or 0),
                cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0),
                cache_read_tokens=int(u.get("cache_read_input_tokens") or 0),
                reasoning_tokens=details.get("thinking_tokens"),
            )
            self._record(
                conn,
                result,
                usage,
                at=at,
                provider="claude_code",
                model=model,
                session=e.get("sessionId") or path.stem,
                project=e.get("cwd"),
                dedupe=f"cc:{msg['id']}",
            )

    # ---------- Codex ----------

    def _codex(
        self,
        conn: sqlite3.Connection,
        path: Path,
        lines: list[str],
        cutoff: datetime,
        state: dict[str, Any],
        result: IngestResult,
    ) -> None:
        if "session" not in state:
            m = UUID_RE.search(path.name)
            state["session"] = m.group(0) if m else path.stem
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t, p = e.get("type"), e.get("payload") or {}
            if t == "session_meta":
                state["session"] = p.get("id") or state["session"]
                state["cwd"] = p.get("cwd") or state.get("cwd")
            elif t == "turn_context":
                state["model"] = p.get("model") or state.get("model")
                state["cwd"] = p.get("cwd") or state.get("cwd")
            elif t == "event_msg" and p.get("type") == "token_count":
                if p.get("rate_limits"):
                    result.rate_limits["codex"] = {"at": e.get("timestamp"), **p["rate_limits"]}
                total = (p.get("info") or {}).get("total_token_usage")
                if not total:
                    continue
                cur = {f: int(total.get(f) or 0) for f in FIELDS}
                prev = state.get("totals") or dict.fromkeys(FIELDS, 0)
                if cur["total_tokens"] <= prev["total_tokens"]:
                    if cur["total_tokens"] < prev["total_tokens"]:
                        state["totals"] = cur  # counter reset: new baseline
                    continue  # repeated event: nothing new
                d = {f: max(0, cur[f] - prev[f]) for f in FIELDS}
                state["totals"] = cur
                at = _ts(e.get("timestamp"))
                if at is None or at < cutoff:
                    continue  # before the backfill window: advance the baseline only
                usage = Usage(
                    input_tokens=max(0, d["input_tokens"] - d["cached_input_tokens"]),
                    output_tokens=d["output_tokens"],
                    cache_write_tokens=d["cache_write_input_tokens"],
                    cache_read_tokens=d["cached_input_tokens"],
                    reasoning_tokens=d["reasoning_output_tokens"],
                )
                self._record(
                    conn,
                    result,
                    usage,
                    at=at,
                    provider="codex",
                    model=state.get("model"),
                    session=state["session"],
                    project=state.get("cwd"),
                    dedupe=f"cx:{state['session']}:{cur['total_tokens']}",
                )
