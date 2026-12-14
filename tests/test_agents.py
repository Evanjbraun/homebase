from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.agents import transcripts as tr
from homebase.agents.detect import classify, resume_ref, scan
from homebase.agents.service import AgentService, build_views, match_transcripts
from homebase.db import open_db

NOW = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
CWD = r"C:\code\acme-api"

# ---------------------------------------------------------------- classify


@pytest.mark.parametrize(
    "name,cmd,expected",
    [
        ("claude.exe", [r"C:\Users\me\.local\bin\claude.exe"], "claude_code"),
        ("claude.exe", ["claude.exe", "--permission-mode", "auto"], "claude_code"),
        ("node", ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"], "claude_code"),
        ("node.exe", ["node.exe", r"C:\npm\node_modules\@openai\codex\bin\codex.js"], "codex"),
        ("codex.exe", [r"...\vendor\x86_64-pc-windows-msvc\bin\codex.exe"], "codex"),
        ("claude.exe", ["claude.exe", "-p", "--output-format", "json"], None),  # headless job
        ("node.exe", ["node.exe", r"...\@openai\codex\bin\codex.js", "exec", "--json"], None),
        ("codex.exe", ["codex.exe", "app-server", "daemon"], None),
        ("codex-code-mode-host.exe", ["codex-code-mode-host.exe", "--listen", "grpc"], None),
        ("bash.exe", ["bash.exe", "-c", "pwd -P >| /tmp/claude-3ba0-cwd"], None),
        ("python.exe", ["python.exe", "claude_helper.py"], None),
    ],
)
def test_classify(name: str, cmd: list[str], expected: str | None) -> None:
    assert classify(name, tuple(cmd)) == expected


def test_resume_ref() -> None:
    assert (
        resume_ref(("claude", "--resume", "3f2a9c1e-aaaa-bbbb-cccc-1234567890ab"))
        == "3f2a9c1e-aaaa-bbbb-cccc-1234567890ab"
    )
    assert resume_ref(("codex", "resume", "01a23cfd-9ee2")) == "01a23cfd-9ee2"
    assert resume_ref(("claude", "--resume")) is None


# ---------------------------------------------------------------- scan with a fake psutil


class FakeProc:
    def __init__(
        self, pid: int, ppid: int, name: str, cmdline: list[str], t: float, cwd: str | None = CWD
    ) -> None:
        self.info = {"pid": pid, "ppid": ppid, "name": name, "cmdline": cmdline, "create_time": t}
        self._cwd = cwd


class FakePsutil:
    def __init__(self, procs: list[FakeProc]) -> None:
        self.procs = {p.info["pid"]: p for p in procs}

    def process_iter(self, attrs: list[str]) -> list[FakeProc]:
        return list(self.procs.values())

    def Process(self, pid: int) -> Any:  # noqa: N802 (mirrors psutil)
        cwd = self.procs[pid]._cwd

        class P:
            def cwd(self) -> str:
                if cwd is None:
                    raise PermissionError("access denied")
                return cwd

        return P()


T0 = NOW.timestamp() - 3600


def test_scan_collapses_chains_and_finds_host_app() -> None:
    fake = FakePsutil(
        [
            FakeProc(1, 0, "explorer.exe", ["explorer.exe"], T0 - 9000),
            FakeProc(2, 1, "WindowsTerminal.exe", ["WindowsTerminal.exe"], T0 - 100),
            FakeProc(3, 2, "pwsh.exe", ["pwsh.exe"], T0 - 50),
            FakeProc(10, 3, "claude.exe", ["claude.exe"], T0),  # native launcher
            FakeProc(
                11,
                10,
                "claude.exe",
                [
                    "claude.exe",
                    "--resume",  # its re-exec child
                    "3f2a9c1e-aaaa-bbbb-cccc-1234567890ab",
                ],
                T0 + 1,
            ),
            FakeProc(12, 11, "bash.exe", ["bash.exe", "-c", "echo claude"], T0 + 5),
            FakeProc(20, 1, "powershell.exe", ["powershell.exe"], T0),
            FakeProc(21, 20, "node.exe", ["node.exe", r"x\@openai\codex\bin\codex.js"], T0 + 10),
            FakeProc(22, 21, "codex.exe", ["codex.exe"], T0 + 11, cwd=None),
            FakeProc(30, 1, "codex.exe", ["codex.exe", "app-server", "--listen"], T0),
            FakeProc(40, 3, "claude.exe", ["claude.exe", "-p", "hi"], T0 + 20),  # headless
        ]
    )
    sessions = scan(fake)
    assert [(s.provider, s.pid) for s in sessions] == [("claude_code", 10), ("codex", 21)]
    claude, codex = sessions
    assert claude.parent_app == "Windows Terminal"
    assert claude.session_ref == "3f2a9c1e-aaaa-bbbb-cccc-1234567890ab"  # merged from child
    assert codex.parent_app == "PowerShell"  # Explorer launcher -> report the shell
    assert codex.cwd == CWD


def test_scan_survives_access_denied_cwd() -> None:
    fake = FakePsutil([FakeProc(5, 0, "claude.exe", ["claude.exe"], T0, cwd=None)])
    (s,) = scan(fake)
    assert s.cwd is None


# ---------------------------------------------------------------- transcripts


def write_jsonl(path: Path, entries: list[dict[str, Any]], mtime: datetime | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    if mtime:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def ts(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def claude_entries(last: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "user",
            "sessionId": "s1",
            "cwd": CWD,
            "timestamp": ts(20),
            "message": {"role": "user", "content": "Add a rate limiter"},
        },
        {"type": "ai-title", "aiTitle": "Add token-bucket rate limiter", "sessionId": "s1"},
        {
            "type": "assistant",
            "timestamp": ts(19),
            "sessionId": "s1",
            "message": {
                "model": "claude-opus-5-5",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "text", "text": "Reading the gateway."},
                    {"type": "tool_use", "name": "Read"},
                ],
            },
        },
        {
            "type": "user",
            "timestamp": ts(18),
            "sessionId": "s1",
            "message": {"content": [{"type": "tool_result", "content": "..."}]},
        },
        {
            "type": "assistant",
            "timestamp": ts(1),
            "isSidechain": True,
            "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "sub"}]},
        },
        last,
    ]


@pytest.mark.parametrize(
    "last,status",
    [
        (
            {
                "type": "assistant",
                "timestamp": ts(2),
                "message": {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Done. 14 tests pass."}],
                },
            },
            "awaiting_input",
        ),
        (
            {
                "type": "assistant",
                "timestamp": ts(0.3),
                "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use"}]},
            },
            "working",
        ),
        (
            {
                "type": "assistant",
                "timestamp": ts(3),
                "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use"}]},
            },
            "awaiting_input",
        ),  # probably a permission prompt
        (
            {
                "type": "user",
                "timestamp": ts(0.5),
                "message": {"content": [{"type": "tool_result", "content": "ok"}]},
            },
            "working",
        ),
        (
            {
                "type": "assistant",
                "timestamp": ts(90),
                "message": {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "old"}],
                },
            },
            "idle",
        ),
    ],
)
def test_claude_status(tmp_path: Path, last: dict[str, Any], status: str) -> None:
    p = write_jsonl(tmp_path / "s1.jsonl", claude_entries(last))
    s = tr.summarize_claude(p, NOW)
    assert s.status == status
    assert s.title == "Add token-bucket rate limiter" and s.last_prompt == "Add a rate limiter"
    assert s.session_id == "s1" and s.cwd == CWD


def test_claude_last_message_ignores_sidechains(tmp_path: Path) -> None:
    last = {
        "type": "assistant",
        "timestamp": ts(2),
        "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]},
    }
    s = tr.summarize_claude(write_jsonl(tmp_path / "a.jsonl", claude_entries(last)), NOW)
    assert s.last_message == "Done." and s.model == "claude-opus-5-5"
    assert s.waiting_reason == "finished its turn"


def test_tail_reading_skips_partial_line(tmp_path: Path) -> None:
    big = [{"type": "user", "timestamp": ts(500), "message": {"content": "x" * 5000}}] * 80
    p = write_jsonl(tmp_path / "big.jsonl", [*big, {"type": "ai-title", "aiTitle": "T"}])
    assert p.stat().st_size > tr.TAIL_BYTES
    entries = tr.read_tail(p)
    assert entries[-1] == {"type": "ai-title", "aiTitle": "T"} and len(entries) < 80


def test_encode_cwd() -> None:
    assert (
        tr.encode_cwd(r"C:\Users\me\OneDrive\Desktop\workspace\projects\demo")
        == "C--Users-me-OneDrive-Desktop-workspace-projects-demo"
    )
    assert tr.encode_cwd("/home/me/my.repo") == "-home-me-my-repo"


def codex_entries(*events: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "session_meta",
            "timestamp": ts(30),
            "payload": {"id": "01a23cfd-9ee2-7323-82b8-d3b48ec24653", "cwd": CWD},
        },
        {"type": "turn_context", "timestamp": ts(30), "payload": {"cwd": CWD, "model": "gpt-6.1"}},
        {
            "type": "event_msg",
            "timestamp": ts(29),
            "payload": {"type": "user_message", "message": "Fix the e2e check"},
        },
        *events,
    ]


@pytest.mark.parametrize(
    "events,status",
    [
        (
            [{"type": "event_msg", "timestamp": ts(1), "payload": {"type": "task_started"}}],
            "working",
        ),
        (
            [
                {
                    "type": "event_msg",
                    "timestamp": ts(2),
                    "payload": {"type": "task_complete", "last_agent_message": "Fixed; CI green."},
                }
            ],
            "awaiting_input",
        ),
        (
            [
                {
                    "type": "event_msg",
                    "timestamp": ts(0.2),
                    "payload": {"type": "exec_approval_request"},
                }
            ],
            "awaiting_input",
        ),
        (
            [{"type": "event_msg", "timestamp": ts(120), "payload": {"type": "task_complete"}}],
            "idle",
        ),
    ],
)
def test_codex_status(tmp_path: Path, events: list[dict[str, Any]], status: str) -> None:
    p = write_jsonl(
        tmp_path / "rollout-2026-12-07T17-30-00-01a23cfd-9ee2-7323-82b8-d3b48ec24653.jsonl",
        codex_entries(*events),
    )
    s = tr.summarize_codex(p, NOW)
    assert s.status == status and s.model == "gpt-6.1" and s.cwd == CWD
    assert s.session_id == "01a23cfd-9ee2-7323-82b8-d3b48ec24653"
    assert s.last_prompt == "Fix the e2e check"
    assert tr.codex_cwd(p) == CWD


# ---------------------------------------------------------------- matching + service


def _session(
    pid: int, started_min_ago: float, provider: str = "claude_code", ref: str | None = None
) -> Any:
    from homebase.agents.detect import DetectedSession

    return DetectedSession(
        provider,
        pid,
        "claude",
        CWD,
        NOW - timedelta(minutes=started_min_ago),
        "Windows Terminal",
        ref,
    )


def test_matching_by_folder_time_and_exact(tmp_path: Path) -> None:
    proj = tmp_path / ".claude" / "projects" / tr.encode_cwd(CWD)
    last = {
        "type": "assistant",
        "timestamp": ts(2),
        "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "x"}]},
    }
    write_jsonl(proj / "old-session.jsonl", claude_entries(last), NOW - timedelta(days=2))
    write_jsonl(proj / "newer.jsonl", claude_entries(last), NOW - timedelta(minutes=5))
    write_jsonl(proj / "newest.jsonl", claude_entries(last), NOW - timedelta(minutes=3))
    write_jsonl(proj / "3f2a9c1e-resumed.jsonl", claude_entries(last), NOW - timedelta(minutes=9))

    a, b = _session(100, 30), _session(200, 10)
    c = _session(300, 60, ref="3f2a9c1e")
    stale = _session(400, 0)  # started after every remaining transcript was last written
    m = match_transcripts([a, b, c, stale], tmp_path, NOW)
    assert Path(m[c.id][0].path).name == "3f2a9c1e-resumed.jsonl" and m[c.id][1] == "exact"
    assert Path(m[b.id][0].path).name == "newest.jsonl"  # newest process picks first
    assert Path(m[a.id][0].path).name == "newer.jsonl"
    assert stale.id not in m  # old-session.jsonl predates it: no guess

    views = build_views([a, b, c, stale], m)
    assert views[0].status == "awaiting_input" and views[-1].status == "unknown"


def test_service_persists_broadcasts_on_change_and_marks_ended(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    events: list[tuple[str, Any]] = []

    async def broadcast(t: str, p: Any) -> int:
        events.append((t, p))
        return len(events)

    running = [_session(100, 30)]
    svc = AgentService(
        conn, broadcast, home=tmp_path, scanner=lambda: list(running), now=lambda: NOW
    )
    assert asyncio.run(svc.refresh()) is True
    assert asyncio.run(svc.refresh()) is False  # nothing changed: no broadcast
    assert len(events) == 1 and events[0][1][0]["tier"] == "detected"
    running.clear()
    asyncio.run(svc.refresh())
    row = conn.execute("SELECT status, ended_at FROM agent_sessions").fetchone()
    assert row["status"] == "ended" and row["ended_at"]


def test_service_reports_scan_errors(tmp_path: Path) -> None:
    def boom() -> list[Any]:
        raise PermissionError("denied")

    svc = AgentService(
        open_db(tmp_path / "t.db"),
        lambda *_: asyncio.sleep(0, 0),  # type: ignore[arg-type,return-value]
        scanner=boom,
    )
    assert asyncio.run(svc.refresh()) is False and "denied" in (svc.error or "")


def test_demo_agents_api(demo_client: TestClient) -> None:
    data = demo_client.get("/api/agents").json()
    statuses = [a["status"] for a in data["agents"]]
    assert statuses == ["awaiting_input", "working", "idle"]  # waiting on you sorts first
    one = demo_client.get(f"/api/agents/{data['agents'][0]['id']}").json()
    assert one["tier"] == "detected" and one["last_message"]
    assert demo_client.get("/api/agents/nope").status_code == 404
