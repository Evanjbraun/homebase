"""CLI: arguments, a busy port, and the ready line."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from homebase import __main__ as cli


def test_service_needs_an_action() -> None:
    assert cli._parse(["service", "install"]).action == "install"
    with pytest.raises(SystemExit):
        cli._parse(["service"])
    with pytest.raises(SystemExit):
        cli._parse(["tools", "install"])
    assert cli._parse([]).command == "serve" and cli._parse(["tools", "--wait", "60"]).wait == 60


def test_busy_port_is_explained_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert not cli._port_free(port)
        monkeypatch.setattr(cli, "_homebase_at", lambda _: False)
        args = cli._parse(["--port", str(port), "--no-browser", "--data-dir", str(tmp_path)])
        assert cli.serve(args) == 1
        assert f"Port {port} is in use by another program" in capsys.readouterr().out
        monkeypatch.setattr(cli, "_homebase_at", lambda _: True)
        assert cli.serve(args) == 0
        assert "already running" in capsys.readouterr().out


def test_ready_line_is_flushed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    printed: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "builtins.print",
        lambda *a, flush=False, **k: printed.append((" ".join(map(str, a)), flush)),
    )
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_port_free", lambda _: True)
    args = cli._parse(["--no-browser", "--data-dir", str(tmp_path), "--port", "8799"])
    assert cli.serve(args) == 0
    ready = next(p for p in printed if p[0].startswith("Homebase "))
    assert ready[1] is True  # visible right away even when output is a pipe or a log


def test_service_mode_takes_over_from_a_terminal_homebase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    free = iter([False, False, True, True])  # a terminal Homebase holds the port, then closes
    monkeypatch.setattr(cli, "_port_free", lambda _: next(free))
    monkeypatch.setattr(cli, "_homebase_at", lambda _: True)
    slept: list[float] = []
    monkeypatch.setattr(cli.time, "sleep", slept.append)
    started: list[dict[str, object]] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **k: started.append(k))
    monkeypatch.setattr(cli, "_log_to", lambda path: started.append({"log": path}))
    args = cli._parse(["--service", "--data-dir", str(tmp_path), "--port", "8799"])
    assert cli.serve(args) == 0
    assert slept and started[0] == {"log": tmp_path / "homebase.log"} and args.no_browser
    assert started[1]["port"] == 8799  # started once the port was free
