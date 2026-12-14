"""Run Homebase in the background, started when you log in, so it doesn't stop when its
terminal closes. Per user, no admin rights:

- macOS: a launchd agent (~/Library/LaunchAgents/local.homebase.plist)
- Linux: a systemd user service (~/.config/systemd/user/homebase.service)
- Windows: a Task Scheduler task "Homebase" that runs at logon, with no time limit

The service runs `python -m homebase --service` with the PATH you installed it from (so
it finds claude, codex, and gh): no browser, output in homebase.log in the data folder,
and if a Homebase you started in a terminal holds the port, it waits and takes over
when that terminal closes. Open http://127.0.0.1:<port>/ yourself.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

LABEL = "local.homebase"
UNIT = "homebase.service"
TASK = "Homebase"
LOG_FILE = "homebase.log"


Runner = Callable[[list[str]], tuple[int, str]]


@dataclass
class Plan:
    files: dict[Path, bytes] = field(default_factory=dict)  # written before the commands
    commands: list[list[str]] = field(default_factory=list)
    remove: list[Path] = field(default_factory=list)  # deleted after the commands
    ignore_failures: set[int] = field(default_factory=set)  # command indexes allowed to fail
    notes: list[str] = field(default_factory=list)


def platform_key(name: str | None = None) -> str:
    name = name or sys.platform
    return "windows" if name == "win32" else "macos" if name == "darwin" else "linux"


def python_for_service(executable: str | None = None, platform: str | None = None) -> str:
    """On Windows, pythonw.exe: same Python, no console window."""
    exe = Path(executable or sys.executable)
    if platform_key(platform) == "windows":
        quiet = exe.with_name("pythonw.exe")
        if quiet.exists():
            return str(quiet)
    return str(exe)


def serve_argv(python: str, port: int, data_dir: Path | None) -> list[str]:
    argv = [python, "-m", "homebase", "--service", "--port", str(port)]
    if data_dir is not None:
        argv += ["--data-dir", str(data_dir)]
    return argv


def _systemd_quote(arg: str) -> str:
    if arg and not any(c in arg for c in " \t\"\\'$%"):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def task_xml(argv: list[str], user: str) -> str:
    """A logon task: least privilege, no 72-hour limit, restart on failure, one instance."""
    args = subprocess.list2cmdline(argv[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Homebase local dashboard</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
    <StartWhenAvailable>true</StartWhenAvailable>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(argv[0])}</Command>
      <Arguments>{escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def install_plan(
    platform: str,
    argv: list[str],
    *,
    home: Path,
    data_dir: Path,
    path_env: str,
    user: str = "",
    uid: int = 0,
) -> Plan:
    plan = Plan()
    log = data_dir / LOG_FILE
    if platform == "macos":
        plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        plan.files[plist] = plistlib.dumps(
            {
                "Label": LABEL,
                "ProgramArguments": argv,
                "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False},
                "EnvironmentVariables": {"PATH": path_env},
                "StandardOutPath": str(log),
                "StandardErrorPath": str(log),
            }
        )
        plan.commands = [
            ["launchctl", "bootout", f"gui/{uid}/{LABEL}"],
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist)],
        ]
        plan.ignore_failures = {0}  # not loaded yet
    elif platform == "linux":
        unit = home / ".config" / "systemd" / "user" / UNIT
        text = (
            "[Unit]\nDescription=Homebase local dashboard\n\n"
            "[Service]\n"
            f"ExecStart={' '.join(_systemd_quote(a) for a in argv)}\n"
            f"Environment={_systemd_quote('PATH=' + path_env)}\n"
            "Restart=on-failure\nRestartSec=10\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        plan.files[unit] = text.encode("utf-8")
        plan.commands = [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", UNIT],
        ]
        plan.notes.append("To keep it running after you log out: `loginctl enable-linger $USER`.")
    else:
        xml = data_dir / "homebase-task.xml"
        plan.files[xml] = task_xml(argv, user).encode("utf-16")
        plan.commands = [
            ["schtasks", "/Create", "/TN", TASK, "/XML", str(xml), "/F"],
            ["schtasks", "/Run", "/TN", TASK],
        ]
        plan.remove = [xml]
    plan.notes.insert(0, f"Logs: {log}")
    return plan


def uninstall_plan(platform: str, *, home: Path, uid: int = 0) -> Plan:
    plan = Plan()
    if platform == "macos":
        plan.commands = [["launchctl", "bootout", f"gui/{uid}/{LABEL}"]]
        plan.remove = [home / "Library" / "LaunchAgents" / f"{LABEL}.plist"]
        plan.ignore_failures = {0}
    elif platform == "linux":
        plan.commands = [
            ["systemctl", "--user", "disable", "--now", UNIT],
            ["systemctl", "--user", "daemon-reload"],
        ]
        plan.remove = [home / ".config" / "systemd" / "user" / UNIT]
        plan.ignore_failures = {0}
    else:
        plan.commands = [
            ["schtasks", "/End", "/TN", TASK],
            ["schtasks", "/Delete", "/TN", TASK, "/F"],
        ]
        plan.ignore_failures = {0}  # not running
    return plan


def installed_command(platform: str, uid: int = 0) -> list[str]:
    """Exits 0 when the service is installed."""
    if platform == "macos":
        return ["launchctl", "print", f"gui/{uid}/{LABEL}"]
    if platform == "linux":
        return ["systemctl", "--user", "is-enabled", UNIT]
    return ["schtasks", "/Query", "/TN", TASK]


def installed() -> bool:
    code, _ = run(installed_command(platform_key(), current_uid()))
    return code == 0


def install(
    port: int,
    data_dir: Path,
    *,
    explicit_data_dir: Path | None = None,
) -> tuple[bool, list[str]]:
    """Install for the current user from the Python running now, and start it."""
    platform = platform_key()
    argv = serve_argv(python_for_service(), port, explicit_data_dir)
    plan = install_plan(
        platform,
        argv,
        home=Path.home(),
        data_dir=data_dir,
        path_env=os.environ.get("PATH", ""),
        user=current_user(),
        uid=current_uid(),
    )
    ok, lines = execute(plan)
    return ok, lines + (plan.notes if ok else [])


def status_command(platform: str, uid: int = 0) -> list[str]:
    if platform == "macos":
        return ["launchctl", "print", f"gui/{uid}/{LABEL}"]
    if platform == "linux":
        return ["systemctl", "--user", "status", UNIT, "--no-pager"]
    return ["schtasks", "/Query", "/TN", TASK, "/FO", "LIST"]


def run(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return p.returncode, (p.stdout + p.stderr).strip()


def execute(plan: Plan, runner: Runner | None = None) -> tuple[bool, list[str]]:
    """Write files, run commands, remove files. Stops at the first unexpected failure."""
    out: list[str] = []
    for path, data in plan.files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        out.append(f"wrote {path}")
    for i, argv in enumerate(plan.commands):
        code, text = (runner or run)(argv)
        if code != 0 and i not in plan.ignore_failures:
            out.append(f"! `{' '.join(argv)}` failed: {text[:400]}")
            return False, out
        out.append(f"ran {' '.join(argv[:3])}{' …' if len(argv) > 3 else ''}")
    for path in plan.remove:
        if path.exists():
            path.unlink()
    return True, out


def current_user() -> str:
    domain, name = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    return f"{domain}\\{name}" if domain else name


def current_uid() -> int:
    getuid = getattr(os, "getuid", None)
    return int(getuid()) if getuid else 0
