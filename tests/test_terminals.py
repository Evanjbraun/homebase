from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.agents.activity import ActivityTracker, is_waiting_output, strip_ansi
from homebase.agents.pty_session import TerminalManager, cleanup_orphans
from homebase.db import open_db
from homebase.server import create_app
from homebase.settings import load_config

from .conftest import BASE, PORT, TOKEN, WS

H = {"X-Homebase-Token": TOKEN}
ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- activity


def test_strip_ansi_and_waiting_detection() -> None:
    raw = "\x1b[2J\x1b[1;32m❯ 1. Yes\x1b[0m\r\n\x1b]0;title\x07Enter to select · Esc to cancel"
    assert "\x1b" not in strip_ansi(raw)
    assert is_waiting_output(raw)
    assert not is_waiting_output("Esc to cancel")  # one hint alone isn't enough
    # Real Claude Code bytes for its trust prompt: words placed with column moves.
    claude = (
        "\x1b[2G\x1b[37m\x1b[2mEnter\x1b[8Gto\x1b[11Gconfirm\x1b[19G·"
        "\x1b[21GEsc\x1b[25Gto\x1b[28Gcancel\x1b[0m"
    )
    assert is_waiting_output(claude)
    assert is_waiting_output("Enter\x1b[1Cto\x1b[1Cselect\x1b[3CEsc\x1b[1Cto\x1b[1Ccancel")


def test_tracker_states() -> None:
    t = [0.0]
    tr = ActivityTracker(clock=lambda: t[0])
    tr.feed("compiling...")
    assert tr.status == "working"
    t[0] = 5.0
    assert tr.status == "ready"
    tr.feed("Do you want to proceed? (y/n)")
    assert tr.status == "awaiting_input"
    tr.user_input()
    assert tr.status == "working"  # answered; new output decides from here
    tr.exited = True
    assert tr.status == "exited"


# ---------------------------------------------------------------- manager with a fake PTY


class FakeBackend:
    """Echoes input back as output, like a terminal with local echo."""

    instances: list[FakeBackend] = []

    def __init__(self, argv: list[str], cwd: str, rows: int, cols: int) -> None:
        self.argv, self.cwd, self.size = argv, cwd, (rows, cols)
        self.pid = 4242 + len(FakeBackend.instances)
        self.written: list[str] = []
        self.alive = True
        self._out: Callable[[str], None] | None = None
        self._exit: Callable[[], None] | None = None
        FakeBackend.instances.append(self)

    def start_reader(self, on_data: Callable[[str], None], on_exit: Callable[[], None]) -> None:
        self._out, self._exit = on_data, on_exit
        on_data("Welcome to the agent\r\n> ")

    def write(self, data: str) -> None:
        self.written.append(data)
        assert self._out
        self._out(data)

    def resize(self, rows: int, cols: int) -> None:
        self.size = (rows, cols)

    def kill(self) -> None:
        self.alive = False
        assert self._exit
        self._exit()

    def isalive(self) -> bool:
        return self.alive


def manager(tmp_path: Path) -> TerminalManager:
    FakeBackend.instances.clear()
    return TerminalManager(
        open_db(tmp_path / "t.db"), backend_factory=FakeBackend, which=lambda b: f"/usr/bin/{b}"
    )


def test_argv_for_new_and_resumed_sessions(tmp_path: Path) -> None:
    m = manager(tmp_path)
    assert m.build_argv("claude_code", None) == ["/usr/bin/claude"]
    assert m.build_argv("claude_code", "abc-123") == ["/usr/bin/claude", "--resume", "abc-123"]
    assert m.build_argv("codex", "abc-123") == ["/usr/bin/codex", "resume", "abc-123"]
    with pytest.raises(ValueError):
        m.build_argv("bash", None)
    with pytest.raises(FileNotFoundError):
        TerminalManager(m.conn, which=lambda _: None).build_argv("codex", None)


def test_launch_io_exit_and_persistence(tmp_path: Path) -> None:
    m = manager(tmp_path)

    async def go() -> None:
        s = m.launch("claude_code", str(tmp_path))
        await asyncio.sleep(0)  # let the reader callback land on the loop
        backlog, q = m.attach(s.id, key=1)
        assert "Welcome to the agent" in backlog
        m.write(s.id, "hello\r")
        await asyncio.sleep(0)
        assert await q.get() == "hello\r"
        m.resize(s.id, 1000, 3)  # clamped
        assert FakeBackend.instances[0].size == (300, 10)
        m.kill(s.id)
        await asyncio.sleep(0)
        assert await q.get() is None and s.tracker.status == "exited"

    asyncio.run(go())
    row = m.conn.execute("SELECT tier, status, ended_at, cmdline FROM agent_sessions").fetchone()
    assert row["tier"] == "managed" and row["status"] == "exited" and row["ended_at"]
    actions = [r[0] for r in m.conn.execute("SELECT action FROM audit")]
    assert actions == ["terminal.launch", "terminal.kill"]


def test_launch_rejects_missing_folder(tmp_path: Path) -> None:
    m = manager(tmp_path)

    async def go() -> None:
        with pytest.raises(NotADirectoryError):
            m.launch("codex", str(tmp_path / "nope"))

    asyncio.run(go())


def test_ring_buffer_is_capped(tmp_path: Path) -> None:
    from homebase.agents import pty_session

    m = manager(tmp_path)

    async def go() -> None:
        s = m.launch("codex", str(tmp_path))
        for _ in range(100):
            m._on_output(s.id, "x" * 10_000)
        assert s.buffered <= pty_session.RING_CHARS + 10_000

    asyncio.run(go())


# ---------------------------------------------------------------- orphan cleanup


class FakeProcModule:
    def __init__(self, live: dict[int, list[str]]) -> None:
        self.live = live
        self.killed: list[int] = []

    def Process(self, pid: int) -> Any:  # noqa: N802
        if pid not in self.live:
            raise ProcessLookupError(pid)
        mod = self

        class P:
            def cmdline(self) -> list[str]:
                return mod.live[pid]

            def kill(self) -> None:
                mod.killed.append(pid)

        return P()


def test_cleanup_orphans_only_kills_matching_identity(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    rows = [
        ("a", 10, "/usr/bin/claude"),
        ("b", 20, "/usr/bin/codex resume x"),
        ("c", 30, "/usr/bin/claude"),
    ]
    for sid, pid, cmd in rows:
        conn.execute(
            "INSERT INTO agent_sessions (id, provider, tier, pid, cmdline, status)"
            " VALUES (?, 'claude_code', 'managed', ?, ?, 'working')",
            (sid, pid, cmd),
        )
    ps = FakeProcModule(
        {
            10: ["/usr/bin/claude"],  # same identity -> orphan, kill
            20: ["/usr/bin/python", "server"],
        }
    )  # PID reused -> leave alone
    assert cleanup_orphans(conn, ps) == [10] and ps.killed == [10]
    assert (
        conn.execute("SELECT COUNT(*) FROM agent_sessions WHERE ended_at IS NULL").fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------- end to end over the WebSocket


@pytest.fixture
def term_client(tmp_path: Path) -> Iterator[TestClient]:
    FakeBackend.instances.clear()
    tm = TerminalManager(
        open_db(":memory:"), backend_factory=FakeBackend, which=lambda b: f"/usr/bin/{b}"
    )
    (tmp_path / "config.toml").write_text("[agents]\ndetect = false\n")  # no real-machine scan
    app = create_app(
        load_config(tmp_path),
        token=TOKEN,
        port=PORT,
        scheduler_loop=False,
        connectors=[],
        terminal_manager=tm,
    )
    with TestClient(app, base_url=BASE) as c:
        yield c


def _recv_until(ws: Any, kind: str) -> dict[str, Any]:
    for _ in range(50):
        msg: dict[str, Any] = ws.receive_json()
        if msg["type"] == kind:
            return msg
    raise AssertionError(f"never got {kind}")


def test_launch_attach_type_and_kill_over_ws(term_client: TestClient, tmp_path: Path) -> None:
    r = term_client.post(
        "/api/terminals", headers=H, json={"provider": "claude_code", "cwd": str(tmp_path)}
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    agents = term_client.get("/api/agents").json()["agents"]
    assert any(a["id"] == sid and a["tier"] == "managed" for a in agents)

    with term_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        _recv_until(ws, "snapshot")
        ws.send_json({"type": "term.attach", "id": sid})
        snap = _recv_until(ws, "term.snapshot")
        assert "Welcome to the agent" in snap["data"] and snap["ended"] is False
        ws.send_json({"type": "term.input", "id": sid, "data": "ls\r"})
        out = _recv_until(ws, "term.output")
        assert out["data"] == "ls\r" and "seq" not in out  # unsequenced, per-client
        assert FakeBackend.instances[0].written == ["ls\r"]
        ws.send_json({"type": "term.resize", "id": sid, "rows": 40, "cols": 120})
        ws.send_json({"type": "term.input", "id": "managed:nope", "data": "x"})
        assert _recv_until(ws, "term.error")["message"] == "no such terminal"
        term_client.post(f"/api/terminals/{sid}/kill", headers=H)
        _recv_until(ws, "term.exit")
    assert FakeBackend.instances[0].size == (40, 120)


def test_launch_validation(term_client: TestClient, tmp_path: Path) -> None:
    bad = [
        {"provider": "bash", "cwd": str(tmp_path)},
        {"provider": "codex", "cwd": str(tmp_path / "missing")},
        {"provider": "codex", "cwd": str(tmp_path), "resume": "x; rm -rf /"},
    ]
    for body in bad:
        assert term_client.post("/api/terminals", headers=H, json=body).status_code == 422
    assert term_client.post("/api/terminals", json=bad[0]).status_code == 401  # token needed
    assert term_client.post("/api/terminals/managed:nope/kill", headers=H).status_code == 404


def test_prompt_receipt_and_errors_preserve_request_identity(
    term_client: TestClient, tmp_path: Path
) -> None:
    from homebase.agents.pty_session import MAX_INPUT_CHARS

    sid = term_client.post(
        "/api/terminals", headers=H, json={"provider": "codex", "cwd": str(tmp_path)}
    ).json()["id"]
    with term_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        _recv_until(ws, "snapshot")
        text = "\x1b[200~first line\rsecond line café 🚀\x1b[201~\r"
        ws.send_json({"type": "term.input", "id": sid, "data": text, "request_id": "prompt-1"})
        ack = _recv_until(ws, "term.input_ack")
        assert ack["request_id"] == "prompt-1" and ack["id"] == sid
        assert FakeBackend.instances[0].written == [text]
        ws.send_json(
            {
                "type": "term.input",
                "id": sid,
                "data": "x" * (MAX_INPUT_CHARS + 1),
                "request_id": "too-long",
            }
        )
        error = _recv_until(ws, "term.error")
        assert error["request_id"] == "too-long" and "too long" in error["message"]
        assert FakeBackend.instances[0].written == [text]  # No truncated/partial prompt.
        term_client.post(f"/api/terminals/{sid}/kill", headers=H)
        ws.send_json({"type": "term.input", "id": sid, "data": "hi\r", "request_id": "ended"})
        error = _recv_until(ws, "term.error")
        assert error["request_id"] == "ended" and "ended" in error["message"]


def test_closing_view_keeps_process_and_output_for_reopening(
    term_client: TestClient, tmp_path: Path
) -> None:
    sid = term_client.post(
        "/api/terminals", headers=H, json={"provider": "claude_code", "cwd": str(tmp_path)}
    ).json()["id"]
    with term_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        _recv_until(ws, "snapshot")
        ws.send_json({"type": "term.attach", "id": sid})
        _recv_until(ws, "term.snapshot")
        ws.send_json({"type": "term.detach", "id": sid})
        ws.send_json({"type": "term.input", "id": sid, "data": "while closed\r", "request_id": "p"})
        _recv_until(ws, "term.input_ack")
        assert FakeBackend.instances[0].alive
        ws.send_json({"type": "term.attach", "id": sid})
        snap = _recv_until(ws, "term.snapshot")
        assert "while closed" in snap["data"] and not snap["ended"]


def test_adopt_requires_detected_session(demo_client: TestClient) -> None:
    assert demo_client.post("/api/agents/nope/adopt", headers=H).status_code == 404
    # demo:1 has a session id but its demo folder doesn't exist on this machine
    r = demo_client.post("/api/agents/demo:1/adopt", headers=H)
    assert r.status_code == 422


def test_hard_rule_only_the_ws_handler_writes_to_ptys() -> None:
    """No model, job, connector, or REST route may type into a terminal."""
    callers = []
    for path in (ROOT / "homebase").rglob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\bterminals\.write\(|\bmanager\.write\(|\.backend\.write\(", line):
                callers.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    assert len(callers) == 2, callers
    assert any(c.startswith("homebase/server.py") for c in callers)  # term.input handler
    assert any(c.startswith("homebase/agents/pty_session.py") for c in callers)  # write()
    native_callers = []
    for path in (ROOT / "homebase").rglob("*.py"):
        if re.search(r"\bconsole_io\.send_prompt\b", path.read_text(encoding="utf-8")):
            native_callers.append(path.relative_to(ROOT).as_posix())
    assert native_callers == ["homebase/server.py"]  # Explicit authenticated term.prompt only.


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY backend is Windows-only")
def test_real_conpty_roundtrip(tmp_path: Path) -> None:
    from homebase.agents.pty_session import WinPtyBackend

    got: list[str] = []
    done = asyncio.Event()

    async def go() -> None:
        loop = asyncio.get_running_loop()
        b = WinPtyBackend(["cmd.exe", "/c", "echo homebase-pty-ok"], str(tmp_path), 24, 80)
        b.start_reader(
            lambda d: loop.call_soon_threadsafe(got.append, d),
            lambda: loop.call_soon_threadsafe(done.set),
        )
        await asyncio.wait_for(done.wait(), 15)

    asyncio.run(go())
    assert "homebase-pty-ok" in strip_ansi("".join(got))
