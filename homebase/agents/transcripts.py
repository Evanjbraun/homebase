"""Summarize a session's state from the tail of its CLI transcript (status only).

Formats verified on this machine (Claude Code 2.1.x, codex-cli 0.17x). Only the last
TAIL_BYTES are read, so multi-MB transcripts stay cheap. Token usage ingestion is
separate (analytics, M7).

Status rules:
- working: the agent is mid-turn (tool call pending < PERMISSION_WAIT_S, a tool result
  just came back, or the user just sent a prompt) and there was recent activity.
- awaiting_input: the agent finished its turn and is waiting for the user, or a tool
  call has been pending long enough that it's probably a permission prompt.
- idle: nothing for IDLE_AFTER_S.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

TAIL_BYTES = 256 * 1024
IDLE_AFTER_S = 30 * 60
PERMISSION_WAIT_S = 60
TEXT_MAX = 600


@dataclass
class TranscriptSummary:
    path: str
    session_id: str | None
    title: str | None
    last_prompt: str | None
    last_message: str | None
    status: str  # working | awaiting_input | idle | unknown
    last_activity: datetime | None
    model: str | None = None
    cwd: str | None = None
    waiting_reason: str | None = None


def read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> list[dict[str, Any]]:
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # drop the partial first line
        data = f.read()
    out = []
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _ts(s: Any) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 1] + "…"


def _status(kind: str, at: datetime | None, now: datetime) -> tuple[str, str | None]:
    """kind: 'turn_done' | 'tool_pending' | 'approval' | 'in_progress'."""
    if at is None:
        return "unknown", None
    age = (now - at).total_seconds()
    if age > IDLE_AFTER_S:
        return "idle", None
    if kind == "approval":
        return "awaiting_input", "waiting for an approval"
    if kind == "turn_done":
        return "awaiting_input", "finished its turn"
    if kind == "tool_pending" and age > PERMISSION_WAIT_S:
        return "awaiting_input", "may be waiting for a permission prompt"
    return "working", None


# ---------------------------------------------------------------- Claude Code


def encode_cwd(cwd: str) -> str:
    """~/.claude/projects/<encoded-cwd>: every non-alphanumeric char becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _claude_text(content: Any, *, kind: str) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == kind
        ]
        return "\n".join(p for p in parts if p) or None
    return None


def summarize_claude(path: Path, now: datetime | None = None) -> TranscriptSummary:
    now = now or datetime.now(UTC)
    entries = read_tail(path)
    title = last_prompt = last_message = session_id = model = cwd = None
    state, at = "in_progress", None
    for e in entries:
        t = e.get("type")
        session_id = e.get("sessionId") or session_id
        cwd = e.get("cwd") or cwd
        if t == "ai-title" and e.get("aiTitle"):
            title = e["aiTitle"]
        elif t == "last-prompt" and e.get("lastPrompt"):
            last_prompt = e["lastPrompt"]
        elif t == "assistant" and not e.get("isSidechain"):
            msg = e.get("message") or {}
            model = msg.get("model") or model
            text = _claude_text(msg.get("content"), kind="text")
            if text:
                last_message = text
            stop = msg.get("stop_reason")
            state = (
                "tool_pending"
                if stop == "tool_use"
                else (
                    "turn_done"
                    if stop in ("end_turn", "stop_sequence", "max_tokens", "refusal")
                    else "in_progress"
                )
            )
            at = _ts(e.get("timestamp")) or at
        elif t == "user" and not e.get("isSidechain") and not e.get("isMeta"):
            content = (e.get("message") or {}).get("content")
            is_tool_result = isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content
            )
            if not is_tool_result:
                prompt = _claude_text(content, kind="text")
                if prompt and not prompt.startswith("<"):  # skip command/system wrappers
                    last_prompt = prompt
            state = "in_progress"
            at = _ts(e.get("timestamp")) or at
    if at is None:
        at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    status, why = _status(state, at, now)
    return TranscriptSummary(
        path=str(path),
        session_id=session_id or path.stem,
        title=title,
        last_prompt=_clip(last_prompt),
        last_message=_clip(last_message),
        status=status,
        last_activity=at,
        model=model,
        cwd=cwd,
        waiting_reason=why,
    )


def claude_candidates(home: Path, cwd: str) -> list[Path]:
    d = home / ".claude" / "projects" / encode_cwd(cwd)
    if not d.is_dir():
        return []
    return sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)


# ---------------------------------------------------------------- Codex


def summarize_codex(path: Path, now: datetime | None = None) -> TranscriptSummary:
    now = now or datetime.now(UTC)
    entries = read_tail(path)
    last_prompt = last_message = model = cwd = None
    session_id = None
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", path.name)
    if m:
        session_id = m.group(1)
    state, at = "in_progress", None
    for e in entries:
        t, p = e.get("type"), e.get("payload") or {}
        pt = p.get("type")
        when = _ts(e.get("timestamp"))
        if t in ("session_meta", "turn_context"):
            cwd = p.get("cwd") or cwd
            model = p.get("model") or model
            session_id = p.get("id") if t == "session_meta" and p.get("id") else session_id
        elif t == "event_msg" and pt == "user_message":
            last_prompt = p.get("message") or last_prompt
            state, at = "in_progress", when or at
        elif t == "event_msg" and pt == "agent_message":
            last_message = p.get("message") or last_message
            at = when or at
        elif t == "event_msg" and pt == "task_started":
            state, at = "in_progress", when or at
        elif t == "event_msg" and pt in ("task_complete", "turn_aborted"):
            last_message = p.get("last_agent_message") or last_message
            state, at = "turn_done", when or at
        elif t == "event_msg" and pt and pt.endswith("approval_request"):
            state, at = "approval", when or at
        elif t == "response_item" and when and state != "turn_done":
            at = when
    if at is None:
        at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    status, why = _status(state, at, now)
    return TranscriptSummary(
        path=str(path),
        session_id=session_id,
        title=None,
        last_prompt=_clip(last_prompt),
        last_message=_clip(last_message),
        status=status,
        last_activity=at,
        model=model,
        cwd=cwd,
        waiting_reason=why,
    )


def codex_recent_files(home: Path, now: datetime, days: int = 7) -> list[Path]:
    """Rollouts live in sessions/YYYY/MM/DD of the session's *start* date and keep growing,
    so look back a week of folders (not just today) without walking the whole history."""
    base = home / ".codex" / "sessions"
    files: list[Path] = []
    for d in range(days + 1):
        day = (now - timedelta(days=d)).astimezone()
        folder = base / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
        if folder.is_dir():
            files += folder.glob("rollout-*.jsonl")
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def codex_cwd(path: Path) -> str | None:
    """cwd from the session_meta at the head of a rollout (cheap: first lines only)."""
    try:
        with path.open("rb") as f:
            head = f.read(64 * 1024).decode("utf-8", "replace")
    except OSError:
        return None
    for line in head.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") in ("session_meta", "turn_context"):
            cwd = (e.get("payload") or {}).get("cwd")
            if cwd:
                return str(cwd)
    return None


def same_dir(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))
