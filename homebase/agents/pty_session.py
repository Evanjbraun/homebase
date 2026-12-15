"""Managed agent sessions: Claude Code / Codex launched by Homebase in a PTY.

Windows uses ConPTY via pywinpty; macOS/Linux use the stdlib pty module. Output is
kept in a ring buffer so a browser tab can reattach, and fanned out to attached
WebSocket clients.

HARD RULE: TerminalManager.write() is the only way bytes reach a PTY, and the only
caller is the WebSocket handler relaying the user's own keystrokes. No model, job,
connector, or REST endpoint ever writes to a terminal. A handoff (handoff.py) starts a
new session with launch arguments instead: one fixed sentence naming a brief file.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import shutil
import sqlite3
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ..db import utcnow
from .activity import ActivityTracker

log = logging.getLogger("homebase.pty")
RING_CHARS = 256 * 1024
MAX_INPUT_CHARS = 64 * 1024
PROVIDER_BINARIES = {"claude_code": "claude", "codex": "codex"}


class PtyBackend(Protocol):
    pid: int

    def start_reader(self, on_data: Callable[[str], None], on_exit: Callable[[], None]) -> None: ...

    def write(self, data: str) -> None: ...

    def resize(self, rows: int, cols: int) -> None: ...

    def kill(self) -> None: ...

    def isalive(self) -> bool: ...


class WinPtyBackend:
    def __init__(self, argv: list[str], cwd: str, rows: int, cols: int) -> None:
        from winpty import PtyProcess

        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
        self._proc = PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=(rows, cols))
        self.pid = int(self._proc.pid)

    def start_reader(self, on_data: Callable[[str], None], on_exit: Callable[[], None]) -> None:
        def run() -> None:
            try:
                while True:
                    data = self._proc.read(4096)
                    if data:
                        on_data(data)
                    elif not self._proc.isalive():
                        break
            except (EOFError, OSError):
                pass
            finally:
                on_exit()

        threading.Thread(target=run, name=f"pty-read-{self.pid}", daemon=True).start()

    def write(self, data: str) -> None:
        self._proc.write(data)

    def resize(self, rows: int, cols: int) -> None:
        self._proc.setwinsize(rows, cols)

    def kill(self) -> None:
        with contextlib.suppress(Exception):
            self._proc.terminate(force=True)

    def isalive(self) -> bool:
        return bool(self._proc.isalive())


if sys.platform != "win32":  # POSIX only; the block also keeps mypy-on-Windows honest

    class PosixPtyBackend:
        def __init__(self, argv: list[str], cwd: str, rows: int, cols: int) -> None:
            import fcntl
            import pty
            import subprocess
            import termios

            master, slave = pty.openpty()
            self._master = master
            self.resize(rows, cols)

            def make_ctty() -> None:  # runs in the child: own session + controlling tty
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
            self._proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                preexec_fn=make_ctty,
                close_fds=True,
            )
            os.close(slave)
            self.pid = self._proc.pid

        def start_reader(self, on_data: Callable[[str], None], on_exit: Callable[[], None]) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")

            def run() -> None:
                try:
                    while True:
                        chunk = os.read(self._master, 4096)
                        if not chunk:
                            break
                        on_data(decoder.decode(chunk))
                except OSError:
                    pass
                finally:
                    self._proc.poll()
                    on_exit()

            threading.Thread(target=run, name=f"pty-read-{self.pid}", daemon=True).start()

        def write(self, data: str) -> None:
            os.write(self._master, data.encode("utf-8"))

        def resize(self, rows: int, cols: int) -> None:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(self._master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

        def kill(self) -> None:
            with contextlib.suppress(Exception):
                self._proc.kill()

        def isalive(self) -> bool:
            return self._proc.poll() is None


if sys.platform == "win32":

    def default_backend(argv: list[str], cwd: str, rows: int, cols: int) -> PtyBackend:
        return WinPtyBackend(argv, cwd, rows, cols)

else:

    def default_backend(argv: list[str], cwd: str, rows: int, cols: int) -> PtyBackend:
        return PosixPtyBackend(argv, cwd, rows, cols)


@dataclass
class ManagedSession:
    id: str
    provider: str
    argv: list[str]
    cwd: str
    started_at: datetime
    backend: PtyBackend
    session_ref: str | None = None
    tracker: ActivityTracker = field(default_factory=ActivityTracker)
    buffer: list[str] = field(default_factory=list)
    buffered: int = 0
    listeners: dict[int, asyncio.Queue[str | None]] = field(default_factory=dict)
    ended_at: datetime | None = None

    @property
    def pid(self) -> int:
        return self.backend.pid

    @property
    def cmdline(self) -> str:
        return " ".join(self.argv)

    def append(self, data: str) -> None:
        self.buffer.append(data)
        self.buffered += len(data)
        while self.buffered > RING_CHARS and len(self.buffer) > 1:
            self.buffered -= len(self.buffer.pop(0))

    def backlog(self) -> str:
        return "".join(self.buffer)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "provider": self.provider,
            "tier": "managed",
            "pid": self.pid,
            "cwd": self.cwd,
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "session_ref": self.session_ref,
            "status": self.tracker.status,
            "ended_at": self.ended_at.isoformat(timespec="seconds") if self.ended_at else None,
            "attached": len(self.listeners),
        }


BackendFactory = Callable[[list[str], str, int, int], PtyBackend]


class TerminalManager:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        backend_factory: BackendFactory = default_backend,
        which: Callable[[str], str | None] = shutil.which,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.conn = conn
        self._factory = backend_factory
        self._which = which
        self._on_change = on_change or (lambda: None)
        self.sessions: dict[str, ManagedSession] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # ---------- lifecycle ----------

    def build_argv(
        self, provider: str, resume: str | None, args: list[str] | None = None
    ) -> list[str]:
        binary = PROVIDER_BINARIES.get(provider)
        if binary is None:
            raise ValueError(f"unknown agent provider {provider!r}")
        path = self._which(binary)
        if path is None:
            raise FileNotFoundError(f"`{binary}` not found on PATH")
        if resume is None:
            return [path, *(args or [])]
        return [path, "--resume", resume] if provider == "claude_code" else [path, "resume", resume]

    def launch(
        self,
        provider: str,
        cwd: str,
        *,
        resume: str | None = None,
        args: list[str] | None = None,
        rows: int = 30,
        cols: int = 110,
    ) -> ManagedSession:
        """Start a session. `args` (a new session's launch arguments) come only from
        handoff.launch_args: fixed text, never item content."""
        self._loop = asyncio.get_running_loop()
        if not Path(cwd).is_dir():
            raise NotADirectoryError(f"folder not found: {cwd}")
        argv = self.build_argv(provider, resume, args)
        backend = self._factory(argv, cwd, rows, cols)
        s = ManagedSession(
            id=f"managed:{uuid.uuid4().hex[:12]}",
            provider=provider,
            argv=argv,
            cwd=cwd,
            started_at=datetime.now(UTC),
            backend=backend,
            session_ref=resume,
        )
        self.sessions[s.id] = s
        self.conn.execute(
            "INSERT INTO agent_sessions (id, provider, tier, pid, cmdline, cwd, session_ref,"
            " status, started_at) VALUES (?, ?, 'managed', ?, ?, ?, ?, 'working', ?)",
            (s.id, provider, s.pid, s.cmdline, cwd, resume, s.started_at.isoformat()),
        )
        self._audit(
            "terminal.launch",
            s.id,
            {"provider": provider, "cwd": cwd, "resume": resume, "args": args},
        )
        loop = self._loop

        def on_data(data: str) -> None:  # reader thread -> event loop
            loop.call_soon_threadsafe(self._on_output, s.id, data)

        def on_exit() -> None:
            loop.call_soon_threadsafe(self._on_exit, s.id)

        backend.start_reader(on_data, on_exit)
        self._on_change()
        return s

    def _on_output(self, sid: str, data: str) -> None:
        s = self.sessions.get(sid)
        if s is None:
            return
        s.append(data)
        s.tracker.feed(data)
        for q in s.listeners.values():
            q.put_nowait(data)

    def _on_exit(self, sid: str) -> None:
        s = self.sessions.get(sid)
        if s is None or s.ended_at is not None:
            return
        s.tracker.exited = True
        s.ended_at = datetime.now(UTC)
        self.conn.execute(
            "UPDATE agent_sessions SET status='exited', ended_at=? WHERE id=?", (utcnow(), sid)
        )
        for q in s.listeners.values():
            q.put_nowait(None)  # tells attached clients the process ended
        self._on_change()

    def kill(self, sid: str) -> None:
        s = self._get(sid)
        s.backend.kill()
        self._audit("terminal.kill", sid, {"pid": s.pid})

    async def shutdown(self) -> None:
        for s in list(self.sessions.values()):
            if s.ended_at is None:
                s.backend.kill()
                self._on_exit(s.id)

    # ---------- user I/O (WebSocket handler only) ----------

    def write(self, sid: str, data: str) -> None:
        """The user's keystrokes from the browser. Nothing else may call this."""
        s = self._get(sid)
        if s.ended_at is not None:
            raise ValueError("terminal session has ended")
        if len(data) > MAX_INPUT_CHARS:
            raise ValueError("terminal input is too long")
        s.tracker.user_input()
        s.backend.write(data)

    def resize(self, sid: str, rows: int, cols: int) -> None:
        s = self._get(sid)
        if s.ended_at is None:
            s.backend.resize(max(5, min(rows, 300)), max(10, min(cols, 500)))

    def attach(self, sid: str, key: int) -> tuple[str, asyncio.Queue[str | None]]:
        s = self._get(sid)
        q: asyncio.Queue[str | None] = asyncio.Queue()
        s.listeners[key] = q
        return s.backlog(), q

    def detach(self, sid: str, key: int) -> None:
        s = self.sessions.get(sid)
        if s is not None:
            s.listeners.pop(key, None)

    # ---------- queries ----------

    def _get(self, sid: str) -> ManagedSession:
        s = self.sessions.get(sid)
        if s is None:
            raise KeyError(sid)
        return s

    def live_pids(self) -> set[int]:
        return {s.pid for s in self.sessions.values() if s.ended_at is None}

    def list(self) -> list[dict[str, Any]]:
        return [s.public() for s in self.sessions.values()]

    def _audit(self, action: str, target: str, detail: dict[str, Any]) -> None:
        import json

        self.conn.execute(
            "INSERT INTO audit (at, actor, action, target, detail) VALUES (?, 'user', ?, ?, ?)",
            (utcnow(), action, target, json.dumps(detail)),
        )


def cleanup_orphans(conn: sqlite3.Connection, psutil_mod: Any = None) -> list[int]:
    """After a restart, managed rows with no end time are orphans: their PTY is gone.

    Kill a stored PID only when the live process still has the same command line
    (PIDs get reused); otherwise just clear the stale row. Returns the PIDs killed.
    """
    if psutil_mod is None:
        import psutil

        psutil_mod = psutil
    killed: list[int] = []
    rows = conn.execute(
        "SELECT id, pid, cmdline FROM agent_sessions WHERE tier = 'managed' AND ended_at IS NULL"
    ).fetchall()
    for row in rows:
        pid, stored = row["pid"], (row["cmdline"] or "").strip()
        with contextlib.suppress(Exception):
            proc = psutil_mod.Process(pid)
            live = " ".join(proc.cmdline()).strip()
            if stored and os.path.normcase(live) == os.path.normcase(stored):
                proc.kill()
                killed.append(pid)
        conn.execute(
            "UPDATE agent_sessions SET status='ended', ended_at=? WHERE id=?", (utcnow(), row["id"])
        )
    return killed
