"""CLI: arguments, a busy port, and the ready line."""

from __future__ import annotations

import os
import socket
import tempfile
from pathlib import Path

import pytest

from homebase import __main__ as cli
from homebase import store
from homebase.accounts import GhAccount
from homebase.collector import upsert_server
from homebase.db import open_db
from homebase.settings import load_config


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


# ---------------------------------------------------------------- connectors, doctor, stop


def _seed(tmp_path: Path) -> None:
    conn = open_db(load_config(tmp_path).db_path)
    upsert_server(
        conn,
        "claude_ai_Slack",
        status="connected",
        tools=["mcp__claude_ai_Slack__slack_read_channel", "mcp__claude_ai_Slack__slack_send"],
    )
    upsert_server(conn, "claude_ai_Figma", status="connected", tools=["mcp__claude_ai_Figma__get"])
    for name in ("claude_ai_Gmail", "claude_ai_Jira", "claude_ai_Canva"):
        upsert_server(conn, name, status="needs-auth", tools=[])
    conn.close()


def test_connectors_command_lists_and_switches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    monkeypatch.setattr(cli, "_homebase_at", lambda _: False)

    def run(*words: str) -> tuple[int, str]:
        code = cli.connectors_cmd(cli._parse(["connectors", *words, "--data-dir", str(tmp_path)]))
        return code, capsys.readouterr().out

    code, out = run()
    assert code == 0
    slack = next(line for line in out.splitlines() if "Slack" in line)
    figma = next(line for line in out.splitlines() if "Figma" in line)
    assert slack.lstrip().startswith("off") and "1 read tool" in slack and "suggested" in slack
    assert "suggested" not in figma  # a design tool: listed, not suggested
    assert "3 not signed in" in out and "Gmail" not in out  # a count, not a wall
    assert "Gmail" in run("--all")[1]

    code, out = run("on", "slack")
    assert code == 0 and "Slack: on. Start Homebase to read it" in out
    conn = open_db(load_config(tmp_path).db_path)
    assert store.connector_enabled(conn, "agent:slack")
    conn.execute("UPDATE connectors SET first_found = 1, last_found = 1 WHERE id = 'agent:slack'")
    code, out = run()
    assert "on   Slack" in out and "found 1 (first read: 1)" in out
    assert "The first read found only 1 item(s) in 24 hours" in out

    code, out = run("on", "gmail")
    assert code == 1 and "has no read tools (not signed in)" in out
    code, out = run("on", "nothing")
    assert code == 1 and "No connector matches 'nothing'" in out
    assert run("off", "Slack")[1].strip() == "Slack: off"
    assert not store.connector_enabled(conn, "agent:slack")
    with pytest.raises(SystemExit):
        cli._parse(["connectors", "on"])  # on what?


def test_doctor_treats_optional_tools_as_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gh() -> tuple[list[GhAccount], str | None]:
        return [GhAccount("ghe.corp.com", "me", True, True)], None

    monkeypatch.setattr("homebase.accounts.gh_accounts", gh)
    monkeypatch.setattr("homebase.keystore.get_secret", lambda _: None)
    monkeypatch.setattr("shutil.which", lambda n: f"/bin/{n}" if n in ("claude", "gh") else None)
    args = cli._parse(["doctor", "--data-dir", str(tmp_path)])
    assert cli.doctor(args) == 0
    out = capsys.readouterr().out
    assert "~ codex" in out and "All good (1 optional thing(s) not set up: ~)." in out
    assert "  github       ghe.corp.com (from gh)" in out  # not github.com

    monkeypatch.setattr("shutil.which", lambda n: None)
    assert cli.doctor(args) == 1
    out = capsys.readouterr().out
    assert "! claude" in out and "~ gh" in out and "1 problem(s) found" in out


def test_stop_and_background(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_homebase_at", lambda _: False)
    stop = cli._parse(["stop", "--data-dir", str(tmp_path)])
    assert cli.stop_cmd(stop) == 1
    assert "No Homebase started with --background" in capsys.readouterr().out
    (tmp_path / cli.PID_FILE).write_text("999999")  # long gone
    assert cli.stop_cmd(stop) == 0 and "wasn't running" in capsys.readouterr().out
    assert not (tmp_path / cli.PID_FILE).exists()

    args = cli._parse(["--background", "--port", "8799", "--data-dir", str(tmp_path)])
    log = tmp_path / "homebase.log"
    assert cli.background_argv(args, log)[1:] == [
        "-m", "homebase", "--no-browser", "--port", "8799", "--log-file", str(log),
        "--data-dir", str(tmp_path),
    ]  # fmt: skip


def test_data_dir_keeps_temporary_folders_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", None)  # restored after the test
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, "elsewhere")
    tmp = cli.keep_temp_in(tmp_path)
    assert tmp == tmp_path / "tmp" and tmp.is_dir()
    assert tempfile.gettempdir() == str(tmp) and os.environ["TEMP"] == str(tmp)
