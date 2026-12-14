from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.agents import console_io
from homebase.agents.activity import strip_ansi
from homebase.agents.service import AgentView

from .conftest import TOKEN, WS


def test_console_helper_cannot_open_a_terminal_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    def launch(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["creationflags"] & 0x08000000  # CREATE_NO_WINDOW, including venv children.
        assert not kwargs["creationflags"] & 0x00000008  # DETACHED_PROCESS disables that flag.
        assert json.loads(kwargs["input"])["operation"] == "read"
        return subprocess.CompletedProcess(argv, 0, '{"ok": true, "text": "screen"}')

    monkeypatch.setattr(subprocess, "run", launch)
    assert console_io.read_screen(42, 1000)["text"] == "screen"


@pytest.mark.parametrize(
    "text", ["", "  ", "first\nsecond", "first\rsecond", "x\x1b[201~", "x\x00", "x" * 8193]
)
def test_invalid_prompts_never_reach_helper(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: Any) -> None:
        raise AssertionError("invalid input reached console helper")

    monkeypatch.setattr(console_io, "_helper", unexpected)
    with pytest.raises(ValueError):
        console_io.send_prompt(1, 1.0, text)


def test_existing_terminal_is_controlled_only_by_authenticated_user_frame(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentView(
        id="detected:codex:4242:1000",
        provider="codex",
        tier="detected",
        pid=4242,
        cwd="C:/code/project",
        project="project",
        parent_app="Windows Terminal",
        started_at="1970-01-01T00:16:40+00:00",
        status="awaiting_input",
    )
    demo_client.app.state.agents.views.append(agent)  # type: ignore[attr-defined]
    calls: list[tuple[int, float, str]] = []
    monkeypatch.setattr(console_io, "send_prompt", lambda *args: calls.append(args))
    monkeypatch.setattr(
        console_io, "read_screen", lambda *args: {"ok": True, "text": "original screen"}
    )
    assert demo_client.get(f"/api/agents/{agent.id}/screen").json()["text"] == "original screen"
    with demo_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        ws.receive_json()  # Initial snapshot.
        ws.send_json(
            {"type": "term.prompt", "id": agent.id, "data": "hello café 🚀", "request_id": "p1"}
        )
        ack = ws.receive_json()
        assert ack["type"] == "term.input_ack" and ack["request_id"] == "p1"
        assert calls == [(4242, 1000.0, "hello café 🚀")]
        ws.send_json({"type": "term.prompt", "id": "demo:1", "data": "no", "request_id": "p2"})
        error = ws.receive_json()
        assert error["type"] == "term.error" and error["request_id"] == "p2"
        assert len(calls) == 1
    assert demo_client.post(f"/api/agents/{agent.id}/input", json={"text": "no"}).status_code == 401


@pytest.mark.skipif(sys.platform != "win32", reason="Existing-console input uses Win32")
def test_real_existing_console_screen_input_unicode_and_pid_identity(tmp_path: Path) -> None:
    import psutil

    from homebase.agents.pty_session import WinPtyBackend

    async def run() -> None:
        output: list[str] = []
        loop = asyncio.get_running_loop()
        # A raw console composer, like Codex: Enter during a paste burst inserts
        # a newline. Python input() alone would miss this real-world regression.
        code = textwrap.dedent("""
            import ctypes, msvcrt, time
            from ctypes import wintypes as w
            k = ctypes.WinDLL('kernel32')
            k.GetStdHandle.restype = w.HANDLE
            k.SetConsoleMode.argtypes = [w.HANDLE, w.DWORD]
            k.SetConsoleMode(k.GetStdHandle(-10), 0)
            print('native-ready', flush=True)
            draft, last, received = '', 0, 0
            while received < 2:
                char = msvcrt.getwch()
                now = time.monotonic()
                if char == '\\r':
                    if now - last < 0.12:
                        print('unexpected-newline', flush=True)
                        draft += '\\n'
                        last = now
                    else:
                        text = draft.encode('utf-16-le', 'surrogatepass').decode('utf-16-le')
                        print('received:' + text, flush=True)
                        draft, last = '', 0
                        received += 1
                else:
                    draft += char
                    last = now
            time.sleep(10)
        """)
        backend = WinPtyBackend([sys.executable, "-u", "-c", code], str(tmp_path), 24, 100)
        backend.start_reader(
            lambda text: loop.call_soon_threadsafe(output.append, text), lambda: None
        )

        async def wait_for(text: str) -> None:
            async def poll() -> None:
                while text not in strip_ansi("".join(output)):
                    await asyncio.sleep(0.02)

            await asyncio.wait_for(poll(), 12)

        try:
            await wait_for("native-ready")
            created = psutil.Process(backend.pid).create_time()
            screen = await asyncio.to_thread(console_io.read_screen, backend.pid, created)
            assert "native-ready" in screen["text"]
            with pytest.raises(ValueError, match="ended or changed"):
                await asyncio.to_thread(
                    console_io.send_prompt, backend.pid, created - 60, "must not send"
                )
            prompts = ("hello terminal", "café 🚀")
            # Separate browser clients must not interleave text while Enter is delayed.
            await asyncio.gather(
                *(
                    asyncio.to_thread(console_io.send_prompt, backend.pid, created, text)
                    for text in prompts
                )
            )
            for text in prompts:
                await wait_for("received:" + text)
            received = strip_ansi("".join(output))
            assert received.count("received:hello terminal") == 1
            assert received.count("received:café 🚀") == 1
            assert "must not send" not in received
            assert "unexpected-newline" not in received
        finally:
            backend.kill()

    asyncio.run(run())
