"""CLI entry: `homebase [--demo] [--port N] [--background]`, plus `setup`, `tools`,
`connectors [on|off NAME...]`, `doctor`, `stop`, and `service install|uninstall|status`."""

from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from . import __version__
from .brain.providers.claude_cli import MCP_WAIT_S
from .security import new_token
from .service import LOG_FILE
from .settings import RuntimeSettings, load_config

DEFAULT_PORT = 8765
PORT_WAIT_S = 3
BACKGROUND_WAIT_S = 30
PID_FILE = "homebase.pid"  # the process id of the Homebase started with --background


COMMANDS = ["serve", "setup", "tools", "connectors", "doctor", "stop", "service"]
SERVICE_ACTIONS = ["install", "uninstall", "status"]
SWITCH_ACTIONS = ["on", "off"]


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="homebase",
        description="Local-first action center.",
        epilog="First time? Run `homebase setup`. Keep it running: `homebase service install`.",
    )
    p.add_argument("command", nargs="?", default="serve", choices=COMMANDS)
    p.add_argument(
        "rest",
        nargs="*",
        metavar="args",
        help="service: install | uninstall | status. connectors: on | off NAME...",
    )
    p.add_argument("--demo", action="store_true", help="fake connector + data, no accounts")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--data-dir", type=Path, default=None)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument(
        "--background",
        action="store_true",
        help="keep running after this terminal closes (stop it: `homebase stop`)",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="tools, connectors: list everything, signed-out connectors too",
    )
    p.add_argument("--log-file", type=Path, default=None, help="write all output to this file")
    p.add_argument(
        "--service",
        action="store_true",
        help="how the login service runs it: no browser, logs to homebase.log, and takes the"
        " port over from a Homebase started in a terminal once that closes",
    )
    p.add_argument(
        "--wait", type=float, default=MCP_WAIT_S, help="seconds to wait for MCP servers to connect"
    )
    p.add_argument("--version", action="version", version=f"homebase {__version__}")
    args = p.parse_args(argv)
    args.action = args.rest[0] if args.rest else None
    args.names = args.rest[1:]
    if args.command == "service":
        if args.action not in SERVICE_ACTIONS or args.names:
            p.error("service needs an action: install, uninstall, or status")
    elif args.command == "connectors":
        if args.action is not None and (args.action not in SWITCH_ACTIONS or not args.names):
            p.error("connectors takes `on NAME...` or `off NAME...` (or nothing, to list them)")
    elif args.action is not None:
        p.error(f"unexpected argument {args.action!r}")
    return args


def doctor(args: argparse.Namespace) -> int:
    """Environment report; never prints secrets. `!` is a problem (exit 1); `~` is something
    optional that isn't set up."""
    import asyncio
    import json
    import shutil

    from . import accounts
    from .analytics.budgets import parse_budgets
    from .analytics.pricing import Pricing
    from .connectors.github import normalize_host, pat_secret
    from .connectors.slack import TOKEN_SECRET as SLACK_SECRET
    from .keystore import backend_name, get_secret
    from .mcp_config import prepare, refs
    from .settings import github_host

    problems = warnings = 0

    def line(label: str, value: str, ok: bool = True, optional: bool = False) -> None:
        nonlocal problems, warnings
        if not ok and optional:
            warnings += 1
        elif not ok:
            problems += 1
        print(f"{'  ' if ok else '~ ' if optional else '! '}{label:<12} {value}")

    try:
        config = load_config(args.data_dir, demo=args.demo)
    except Exception as exc:  # unreadable config.toml is the most common setup mistake
        line("config", f"config.toml can't be parsed: {exc}", ok=False)
        return 1
    d = config.data_dir
    line("homebase", __version__)
    line("python", sys.version.split()[0])
    line("data dir", str(d))
    line(
        "database",
        f"{config.db_path} ({'exists' if config.db_path.exists() else 'not created yet'})",
    )
    line("config", "config.toml found" if config.raw else "no config.toml (defaults)")
    for name, why in (
        ("claude", "needed for AI and Claude connectors"),
        ("codex", "optional: a ChatGPT login for sorting and summaries"),
        ("gh", "optional: pull requests"),
    ):
        found = shutil.which(name)
        line(
            name,
            found or f"not found on PATH ({why})",
            ok=found is not None,
            optional=name != "claude",
        )
    line("keyring", backend_name())
    settings = None
    if config.db_path.exists():  # a host saved in Setup wins over config.toml
        from .db import open_db

        settings = RuntimeSettings(open_db(config.db_path), config)
    gh_list, _ = asyncio.run(accounts.gh_accounts())
    logged_in = sorted({a.host for a in gh_list if a.ok})
    try:
        saved = github_host(config, settings)
        host = normalize_host(saved) if saved else accounts.default_gh_host(gh_list)
        where = "" if saved else " (from gh)" if logged_in else " (default)"
        token = " · token stored in keyring" if get_secret(pat_secret(host)) else ""
        if host in logged_in or token:
            line("github", f"{host}{where}{token}")
        else:
            gh = f"gh is logged in to {', '.join(logged_in)}" if logged_in else "gh isn't logged in"
            line(
                "github",
                f"{host}{where}: {gh}. For pull requests: gh auth login --hostname {host},"
                " or set the host in Setup",
                ok=False,
                optional=True,
            )
    except ValueError as exc:
        line("github", f"[connectors.github] host: {exc}", ok=False)
    line("slack", f"token {'stored' if get_secret(SLACK_SECRET) else 'not stored'} in keyring")
    ms = (config.raw.get("connectors", {}).get("msgraph") or {}).get("client_id")
    line(
        "msgraph", "client ID set in config" if ms else "client ID not in config (can be set in UI)"
    )
    mcp_path = d / "mcp.json"
    if mcp_path.exists():
        try:
            servers = json.loads(mcp_path.read_text(encoding="utf-8")).get("mcpServers") or {}
            line("mcp.json", f"{len(servers)} server(s): {', '.join(sorted(servers)) or '-'}")
            for name, unset in prepare(mcp_path).missing.items():
                line("", f"{name} needs {refs(unset)} (environment or OS keyring)", ok=False)
        except ValueError as exc:
            line("mcp.json", f"invalid JSON: {exc}", ok=False)
    else:
        line("mcp.json", "not present (optional)")
    pricing = Pricing.in_data_dir(d)
    line(
        "pricing",
        pricing.error or f"{len(pricing.rates)} model(s), last verified {pricing.last_verified}",
        ok=pricing.error is None,
    )
    budgets, errors = parse_budgets(config.raw.get("budgets"))
    line(
        "budgets",
        f"{len(budgets)} configured" + (f"; {len(errors)} invalid" if errors else ""),
        ok=not errors,
    )
    for e in errors:
        line("", e, ok=False)
    if config.db_path.exists():
        from .db import open_db

        conn = open_db(config.db_path)
        for r in conn.execute("SELECT id, enabled, health, health_msg FROM connectors ORDER BY id"):
            state = f"{'on ' if r['enabled'] else 'off'} {r['health']}"
            line(
                f"  {r['id']}",
                f"{state}{(': ' + r['health_msg']) if r['health_msg'] else ''}",
                ok=not r["enabled"] or r["health"] in ("ok", "unknown"),
            )
        conn.close()
    print()
    if problems:
        print(f"{problems} problem(s) found (!).")
    else:
        optional = f" ({warnings} optional thing(s) not set up: ~)" if warnings else ""
        print(f"All good{optional}.")
    return 0 if not problems else 1


def tools(args: argparse.Namespace) -> int:
    """List the MCP tools the agent collector can use, and fail loudly when it can't.
    Exit 0: every server that should work is connected (signed-out ones don't count).
    1: no MCP tools loaded. 2: a pending, failed, or missing-secret server."""
    import asyncio

    from .accounts import claude_account
    from .brain.providers.claude_cli import ClaudeCLI
    from .db import open_db
    from .scan import report_lines, scan, tool_lines

    config = load_config(args.data_dir)
    account = asyncio.run(claude_account())
    print(f"AI account: {account.summary}")
    if account.connectors is False:
        print("  claude.ai connectors load only with a claude.ai login; local servers still work.")
    print(
        f"Asking the claude CLI which tools it loads (one small Haiku call, no tools run;"
        f" waits up to {args.wait:g} s for servers)...\n",
        flush=True,
    )
    conn = open_db(config.db_path)
    try:
        report, _ = asyncio.run(scan(ClaudeCLI(), config.data_dir, conn, wait_s=args.wait))
    finally:
        conn.close()
    for line in report_lines(report, args.all) + (tool_lines(report) if args.all else []):
        print(line)
    if report.tools and not args.all:
        print("\nList every server and tool: homebase tools --all")
    print(flush=True)
    if report.exit_code == 0:
        connected = sum(s.ready for s in report.servers)
        print(f"OK: {len(report.tools)} tools loaded from {connected} server(s).")
        return 0
    # Fail loudly, on stderr, naming every server that isn't usable and what to do.
    err = sys.stderr
    if report.error:
        print(f"FAILED: the scan couldn't run: {report.error}", file=err)
    elif report.exit_code == 1:
        print("FAILED: no MCP tools loaded, so the collector has nothing to read.", file=err)
    else:
        print(f"FAILED: {len(report.not_ready)} MCP server(s) aren't usable yet.", file=err)
    for s in report.not_ready:
        print(f"  {s.status:<11} {s.name}: {s.note or ''}", file=err)
    for e in report.config_errors:
        print(f"  invalid     {e}", file=err)
    if report.hidden:
        names = ", ".join(sorted({f.name for f in report.hidden}))
        print(f"  hidden      {names}: set up for Claude, not visible to the collector", file=err)
    return report.exit_code


def setup_cmd(args: argparse.Namespace) -> int:
    from functools import partial

    from . import service
    from .brain.providers.claude_cli import ClaudeCLI
    from .db import open_db
    from .scan import ScanReport, scan
    from .setup_wizard import run_wizard

    config = load_config(args.data_dir)
    conn = open_db(config.db_path)

    async def do_scan() -> ScanReport:
        report, _ = await scan(ClaudeCLI(), config.data_dir, conn, wait_s=args.wait)
        return report

    try:
        return run_wizard(
            config,
            conn,
            port=args.port,
            scan=do_scan,
            wait_s=args.wait,
            install_service=partial(
                service.install, args.port, config.data_dir, explicit_data_dir=args.data_dir
            ),
        )
    except (KeyboardInterrupt, EOFError):
        print("\nSetup stopped. Nothing more was saved.")
        return 130
    except ValueError as exc:
        print(f"! {exc}")
        return 1
    finally:
        conn.close()


def connectors_cmd(args: argparse.Namespace) -> int:
    """List Claude connectors, or switch some on or off: the Connectors page's switches. A
    running Homebase picks changes up within seconds."""
    from .collector import list_servers
    from .db import open_db

    config = load_config(args.data_dir)
    conn = open_db(config.db_path)
    try:
        settings = RuntimeSettings(conn, config)
        servers = list_servers(conn)
        if not servers:
            print("No connectors known yet. Find them with: homebase tools")
            return 1
        if args.action:
            return _switch(args, conn, settings, config.raw, servers)
        _list_connectors(args, conn, settings, config.raw, servers)
        return 0
    finally:
        conn.close()


def _switch(
    args: argparse.Namespace,
    conn: sqlite3.Connection,
    settings: RuntimeSettings,
    raw: dict[str, Any],
    servers: list[dict[str, Any]],
) -> int:
    from . import setup
    from .collector import pretty_server, tool_counts
    from .scan import SIGN_IN_URL, off_label

    on = args.action == "on"
    by_name = {s["name"]: s for s in servers}
    code = 0
    for query in args.names:
        name = setup.find_server(list(by_name), query)
        if name is None:
            print(f"! No connector matches {query!r}. List them: homebase connectors --all")
            code = 1
            continue
        sv, label = by_name[name], pretty_server(name)
        if on and tool_counts(sv["tools"])["read"] == 0:
            print(
                f"! {label} has no read tools ({off_label(sv['status'])})."
                f" Sign in at {SIGN_IN_URL}, then: homebase tools"
            )
            code = 1
            continue
        source = setup.switch_server(conn, settings, raw, name, on)
        if not on:
            print(f"{label}: off" if source else f"{label}: was already off")
        elif _homebase_at(args.port):
            print(f"{label}: on. Homebase reads the last 24 hours within a minute.")
        else:
            print(f"{label}: on. Start Homebase to read it: homebase")
    return code


def _list_connectors(
    args: argparse.Namespace,
    conn: sqlite3.Connection,
    settings: RuntimeSettings,
    raw: dict[str, Any],
    servers: list[dict[str, Any]],
) -> None:
    from collections import Counter

    from . import setup
    from .collector import effective_config, pretty_server, thin_first_read, tool_counts
    from .scan import OFF, SIGN_IN_URL, off_label

    cfg = effective_config(raw, conn, settings.get("collector.enabled"))
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM connectors")}
    toggles = setup.ui_sources(cfg)
    state = f"read every {cfg.every_minutes} minutes" if cfg.enabled else "reading is paused"
    print(f"Claude connectors ({state}):")
    hidden = Counter() if args.all else Counter(s["status"] for s in servers if s["status"] in OFF)
    for sv in servers:
        if sv["status"] in hidden:
            continue
        src = toggles.get(sv["name"])
        row = rows.get(src.id) if src else None
        on = bool(row and row["enabled"])
        reads = tool_counts(sv["tools"])["read"]
        bits = [f"{reads} read tool{'s' if reads != 1 else ''}", off_label(sv["status"])]
        if row is not None and row["last_found"] is not None:
            bits.append(f"found {row['last_found']} (first read: {row['first_found']})")
        elif on:
            bits.append("not read yet")
        if not on and reads and setup.is_suggested(sv["name"]):
            bits.append("suggested")
        print(f"  {'on ' if on else 'off'}  {pretty_server(sv['name']):<26} {', '.join(bits)}")
        if on and src and row and thin_first_read(src, row["first_found"], row["last_found"]):
            print(
                f"       ! The first read found only {row['first_found']} item(s) in 24 hours."
                " Expected more? Use Test now or Edit on the Connectors page."
            )
    if hidden:
        counts = ", ".join(f"{n} {off_label(s)}" for s, n in hidden.items())
        print(f"  ...and {counts}. Sign in at {SIGN_IN_URL}. List them: homebase connectors --all")
    print("\nSwitch one on (or off): homebase connectors on slack")


def stop_cmd(args: argparse.Namespace) -> int:
    """Stop the Homebase started with `homebase --background`."""
    import psutil

    pid_path = load_config(args.data_dir).data_dir / PID_FILE
    try:
        pid = int(pid_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("No Homebase started with --background to stop.")
        if _homebase_at(args.port):
            print(
                f"One is running on port {args.port}: close its terminal, or if it's the login"
                " service: homebase service uninstall"
            )
        return 1
    try:
        proc = psutil.Process(pid)
        ours = any("homebase" in part for part in proc.cmdline())
    except psutil.Error:
        ours = False
    if not ours:  # it already ended (its id may belong to another program now)
        pid_path.unlink(missing_ok=True)
        print("It wasn't running.")
        return 0
    proc.terminate()
    try:
        proc.wait(10)
    except psutil.TimeoutExpired:
        proc.kill()
    pid_path.unlink(missing_ok=True)
    print("Stopped.")
    return 0


def background_argv(args: argparse.Namespace, log: Path) -> list[str]:
    """How --background starts the real server: same options, no browser, a log file."""
    argv = [sys.executable, "-m", "homebase", "--no-browser", "--port", str(args.port)]
    argv += ["--log-file", str(log)]
    if args.data_dir is not None:
        argv += ["--data-dir", str(args.data_dir)]
    return argv + (["--demo"] if args.demo else [])


def _spawn_detached(argv: list[str]) -> Any:
    """Start a process that outlives this terminal."""
    import subprocess

    null = subprocess.DEVNULL
    kw: dict[str, Any] = {"stdin": null, "stdout": null, "stderr": null, "close_fds": True}
    if sys.platform != "win32":
        return subprocess.Popen(argv, start_new_session=True, **kw)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:  # some terminals end their whole job when they close: leave it if allowed
        return subprocess.Popen(
            argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw
        )
    except OSError:
        return subprocess.Popen(argv, creationflags=flags, **kw)


def start_background(args: argparse.Namespace) -> int:
    """Start Homebase detached, so it keeps running after this terminal closes: until you
    log out, restart, or run `homebase stop`."""
    url = f"http://127.0.0.1:{args.port}/"
    if not _port_free(args.port):
        if _homebase_at(args.port):
            print(f"Homebase is already running at {url}")
            return 0
        print(
            f"Port {args.port} is in use by another program:"
            f" homebase --background --port {args.port + 1}"
        )
        return 1
    config = load_config(args.data_dir, demo=args.demo)
    log = args.log_file or config.data_dir / LOG_FILE
    proc = _spawn_detached(background_argv(args, log))
    (config.data_dir / PID_FILE).write_text(str(proc.pid), encoding="utf-8")
    for _ in range(int(BACKGROUND_WAIT_S / 0.5)):
        if _homebase_at(args.port):
            break
        if proc.poll() is not None:
            print(f"Homebase didn't start. Its log: {log}")
            return 1
        time.sleep(0.5)
    print(f"Homebase is running in the background at {url}")
    print(f"It keeps running after this terminal closes. Stop it: homebase stop. Log: {log}")
    if not args.no_browser:
        webbrowser.open(url)
    return 0


def keep_temp_in(data_dir: Path) -> Path:
    """Put temporary folders (each AI run's working folder) inside the data folder too, for
    Homebase and the CLIs it starts."""
    tmp = data_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(tmp)
    for var in ("TMPDIR", "TEMP", "TMP"):
        os.environ[var] = str(tmp)
    return tmp


def service_cmd(args: argparse.Namespace) -> int:
    from . import service

    config = load_config(args.data_dir)
    platform = service.platform_key()
    uid = service.current_uid()
    if args.action == "status":
        code, text = service.run(service.status_command(platform, uid))
        print(text or ("installed" if code == 0 else "not installed"))
        print(f"\nRunning: {'yes' if _homebase_at(args.port) else 'no'} (port {args.port})")
        return 0 if code == 0 else 1
    if args.action == "install":
        ok, lines = service.install(args.port, config.data_dir, explicit_data_dir=args.data_dir)
    else:
        plan = service.uninstall_plan(platform, home=Path.home(), uid=uid)
        ok, lines = service.execute(plan)
    for line in lines:
        print(line)
    if ok and args.action == "install":
        print(
            f"Installed: Homebase starts when you log in and keeps running after terminals close."
            f" Open http://127.0.0.1:{args.port}/"
        )
        if _homebase_at(args.port):
            print(
                "A Homebase started from a terminal is running now; the service takes over"
                " when you close it."
            )
    return 0 if ok else 1


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _homebase_at(port: int) -> bool:
    import httpx

    try:
        r = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=2)
        return r.status_code == 200 and r.json().get("ok") is True
    except (httpx.HTTPError, ValueError):
        return False


def _log_to(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 (lives for the process)
    sys.stdout = sys.stderr = f


def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .server import create_app

    if args.service:  # started at login: no browser, a log file, take over from a terminal
        args.no_browser = True
        args.log_file = args.log_file or load_config(args.data_dir).data_dir / LOG_FILE
    if args.log_file:
        _log_to(args.log_file)
    url = f"http://127.0.0.1:{args.port}/"
    if args.service:
        while not _port_free(args.port) and _homebase_at(args.port):
            time.sleep(PORT_WAIT_S)  # a terminal Homebase has the port: wait for it to close
    if not _port_free(args.port):
        if _homebase_at(args.port):
            print(f"Homebase is already running at {url}", flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            return 0
        print(
            f"Port {args.port} is in use by another program. Start Homebase on another port:"
            f" homebase --port {args.port + 1}",
            flush=True,
        )
        return 1
    config = load_config(args.data_dir, demo=args.demo)
    if config.demo:
        # Fresh fake data each demo run; never touches the real database.
        for suffix in ("", "-wal", "-shm"):
            Path(str(config.db_path) + suffix).unlink(missing_ok=True)
    mode = "service" if args.service else "terminal"
    app = create_app(config, token=new_token(), port=args.port, run_mode=mode)
    print(f"Homebase {__version__} {'(demo) ' if config.demo else ''}at {url}", flush=True)
    if not args.log_file and not config.demo:
        print(
            "It stops when this terminal closes. To keep it running: homebase service install",
            flush=True,
        )
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if args.data_dir is not None:
        keep_temp_in(load_config(args.data_dir).data_dir)
    if args.command == "serve" and args.background and not args.service:
        return start_background(args)
    handler = {
        "doctor": doctor,
        "tools": tools,
        "setup": setup_cmd,
        "connectors": connectors_cmd,
        "stop": stop_cmd,
        "service": service_cmd,
    }.get(args.command, serve)
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
