"""Background service plans for each OS, built and executed with a fake runner."""

from __future__ import annotations

import plistlib
from pathlib import Path

from homebase import service

ARGV = service.serve_argv("/py/bin/python", 8765, None)


def test_macos_launch_agent(tmp_path: Path) -> None:
    plan = service.install_plan(
        "macos", ARGV, home=tmp_path, data_dir=tmp_path / "d", path_env="/opt/bin:/usr/bin", uid=501
    )
    (path, data), = plan.files.items()  # fmt: skip
    assert path == tmp_path / "Library" / "LaunchAgents" / "local.homebase.plist"
    plist = plistlib.loads(data)
    assert plist["ProgramArguments"] == ARGV and plist["RunAtLoad"] is True
    assert plist["EnvironmentVariables"]["PATH"] == "/opt/bin:/usr/bin"  # finds claude and gh
    assert plan.commands[-1] == ["launchctl", "bootstrap", "gui/501", str(path)]
    assert 0 in plan.ignore_failures  # bootout before the first install fails harmlessly


def test_linux_user_unit(tmp_path: Path) -> None:
    argv = [*ARGV, "--data-dir", "/home/me/My Data"]
    plan = service.install_plan(
        "linux", argv, home=tmp_path, data_dir=tmp_path, path_env="/usr/bin"
    )
    text = next(iter(plan.files.values())).decode()
    assert "ExecStart=/py/bin/python -m homebase" in text and '"/home/me/My Data"' in text
    assert "Environment=PATH=/usr/bin\n" in text and "Restart=on-failure" in text
    spaced = service.install_plan("linux", argv, home=tmp_path, data_dir=tmp_path, path_env="/a b")
    assert 'Environment="PATH=/a b"' in next(iter(spaced.files.values())).decode()
    assert ["systemctl", "--user", "enable", "--now", "homebase.service"] in plan.commands
    assert any("enable-linger" in n for n in plan.notes)


def test_windows_task_has_no_time_limit(tmp_path: Path) -> None:
    argv = [r"C:\Py\pythonw.exe", "-m", "homebase", "--log-file", r"C:\Users\Me Too\homebase.log"]
    plan = service.install_plan(
        "windows", argv, home=tmp_path, data_dir=tmp_path, path_env="", user="PC\\me"
    )
    xml = plan.files[tmp_path / "homebase-task.xml"].decode("utf-16")
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml  # default 72 h would stop it
    assert "<LogonTrigger>" in xml and "<UserId>PC\\me</UserId>" in xml
    assert "<Command>C:\\Py\\pythonw.exe</Command>" in xml
    assert '"C:\\Users\\Me Too\\homebase.log"' in xml
    assert plan.commands[0][:3] == ["schtasks", "/Create", "/TN"]
    assert plan.remove == [tmp_path / "homebase-task.xml"]


def test_execute_stops_on_an_unexpected_failure(tmp_path: Path) -> None:
    plan = service.install_plan("macos", ARGV, home=tmp_path, data_dir=tmp_path, path_env="")
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> tuple[int, str]:
        calls.append(argv)
        return (1, "not loaded") if argv[1] == "bootout" else (0, "")

    ok, lines = service.execute(plan, runner)
    assert ok and len(calls) == 2 and lines[0].startswith("wrote ")
    ok, lines = service.execute(plan, lambda argv: (5, "denied"))
    assert not ok and "denied" in lines[-1]


def test_uninstall_and_status(tmp_path: Path) -> None:
    unit = tmp_path / ".config" / "systemd" / "user" / "homebase.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("x")
    ok, _ = service.execute(service.uninstall_plan("linux", home=tmp_path), lambda a: (0, ""))
    assert ok and not unit.exists()
    assert service.status_command("windows")[:2] == ["schtasks", "/Query"]
    assert service.platform_key("win32") == "windows" and service.platform_key("darwin") == "macos"
