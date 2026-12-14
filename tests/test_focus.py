"""Show terminal: bring a detected agent's window to the front (never types into it)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.agents import focus
from homebase.agents.service import AgentView
from homebase.security import TOKEN_HEADER

from .conftest import TOKEN

H = {TOKEN_HEADER: TOKEN}


class FakeProc:
    def __init__(self, table: dict[int, tuple[str, str | None, int | None]], pid: int) -> None:
        self.table, self.pid = table, pid

    def name(self) -> str:
        return self.table[self.pid][0]

    def exe(self) -> str:
        exe = self.table[self.pid][1]
        if exe is None:
            raise PermissionError("access denied")
        return exe

    def parent(self) -> FakeProc | None:
        ppid = self.table[self.pid][2]
        return FakeProc(self.table, ppid) if ppid in self.table else None

    def create_time(self) -> float:
        return 1000.0


class FakePsutil:
    def __init__(self, table: dict[int, tuple[str, str | None, int | None]]) -> None:
        self.table = table

    def Process(self, pid: int) -> FakeProc:  # noqa: N802 (psutil's name)
        if pid not in self.table:
            raise ProcessLookupError(pid)
        return FakeProc(self.table, pid)


def test_ancestors_stop_at_desktop_shell() -> None:
    ps = FakePsutil(
        {
            10: ("claude.exe", "C:/bin/claude.exe", 9),
            9: ("pwsh.exe", None, 8),  # exe unreadable: still listed
            8: ("explorer.exe", "C:/Windows/explorer.exe", 1),
            1: ("System", None, None),
        }
    )
    assert focus.ancestors(10, ps) == [
        (10, "claude.exe", "C:/bin/claude.exe"),
        (9, "pwsh.exe", None),
    ]
    assert focus.ancestors(404, ps) == []


def test_pick_window_prefers_folder_in_title() -> None:
    wins = [
        (1, "notes.md - other - Visual Studio Code"),
        (2, "server.py - acme-api - Visual Studio Code"),
    ]
    assert focus.pick_window(wins, "C:/code/acme-api") == 2
    assert focus.pick_window(wins, "C:\\code\\acme-api\\") == 2
    assert focus.pick_window(wins, "C:/code/elsewhere") == 1  # z-order: most recent first
    assert focus.pick_window(wins, None) == 1
    assert focus.pick_window([], "x") is None


def test_mac_app_from_chain() -> None:
    term = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"
    chain = [
        (30, "claude", "/opt/bin/claude"),
        (29, "zsh", "/bin/zsh"),
        (28, "login", None),
        (27, "Terminal", term),
    ]
    assert focus.mac_app_from_chain(chain) == (
        "/System/Applications/Utilities/Terminal.app",
        "Terminal",
    )
    code = (
        "/Applications/Visual Studio Code.app/Contents/Frameworks/"
        "Code Helper.app/Contents/MacOS/Code Helper"
    )
    assert focus.mac_app_from_chain([(5, "Code Helper", code)]) == (
        "/Applications/Visual Studio Code.app",
        "Visual Studio Code",
    )
    assert focus.mac_app_from_chain([(5, "iTerm2", None)]) == ("", "iTerm2")
    assert focus.mac_app_from_chain([(5, "zsh", "/bin/zsh")]) is None


def test_process_matches_guards_pid_reuse() -> None:
    ps = FakePsutil({7: ("claude", None, None)})
    assert focus.process_matches(7, 1001.0, ps)
    assert not focus.process_matches(7, 2000.0, ps)  # same pid, different process
    assert not focus.process_matches(8, 1000.0, ps)  # gone
    assert focus.process_matches(7, None, ps)


def test_unsupported_platform_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(focus, "process_matches", lambda *a: True)
    r = focus.focus_terminal(1, None, None, platform="linux")
    assert not r.ok and "Windows and macOS" in r.message


def _detected(pid: int = 4242) -> AgentView:
    return AgentView(
        id=f"detected:claude_code:{pid}:1000",
        provider="claude_code",
        tier="detected",
        pid=pid,
        cwd="C:/code/acme-api",
        project="acme-api",
        parent_app="Windows Terminal",
        started_at="1970-01-01T00:16:40+00:00",
        status="awaiting_input",
    )


def test_focus_endpoint(demo_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert demo_client.post("/api/agents/nope/focus", headers=H).status_code == 404
    assert demo_client.post("/api/agents/demo:1/focus").status_code in (401, 403)  # token required
    r = demo_client.post("/api/agents/demo:1/focus", headers=H).json()
    assert r["ok"] is False and "Demo" in r["message"]

    calls: list[tuple[Any, ...]] = []

    def fake_focus(pid: int, cwd: str | None, started: float | None) -> focus.FocusResult:
        calls.append((pid, cwd, started))
        return focus.FocusResult(True, "window", "Windows Terminal", "Brought it to the front.")

    monkeypatch.setattr(focus, "focus_terminal", fake_focus)
    demo_client.post("/api/agents/refresh", headers=H)
    svc = demo_client.app.state.agents  # type: ignore[attr-defined]
    svc.views = [*svc.views, _detected()]
    r = demo_client.post(f"/api/agents/{_detected().id}/focus", headers=H).json()
    assert r == {
        "ok": True,
        "level": "window",
        "app": "Windows Terminal",
        "message": "Brought it to the front.",
    }
    assert calls == [(4242, "C:/code/acme-api", 1000.0)]

    managed = _detected(5151)
    managed.id, managed.tier = "managed:abc", "managed"
    svc.views = [*svc.views, managed]
    assert demo_client.post("/api/agents/managed:abc/focus", headers=H).status_code == 422
