"""CLI entry: `homebase [--demo] [--port N]`, plus `setup`, `tools`, `doctor`, and
`service install|uninstall|status`."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import __version__
from .brain.providers.claude_cli import MCP_WAIT_S
from .security import new_token
from .service import LOG_FILE
from .settings import load_config

DEFAULT_PORT = 8765
PORT_WAIT_S = 3


COMMANDS = ["serve", "setup", "tools", "doctor", "service"]
SERVICE_ACTIONS = ["install", "uninstall", "status"]


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="homebase",
        description="Local-first action center.",
        epilog="First time? Run `homebase setup`. Keep it running: `homebase service install`.",
    )
    p.add_argument("command", nargs="?", default="serve", choices=COMMANDS)
    p.add_argument("action", nargs="?", choices=SERVICE_ACTIONS, help="for `service`")
    p.add_argument("--demo", action="store_true", help="fake connector + data, no accounts")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--data-dir", type=Path, default=None)
    p.add_argument("--no-browser", action="store_true")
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
    if args.command == "service" and args.action is None:
        p.error("service needs an action: install, uninstall, or status")
    if args.action is not None and args.command != "service":
        p.error(f"unexpected argument {args.action!r}")
    return args


def doctor(args: argparse.Namespace) -> int:
    """Environment report. Never prints secrets: only whether they exist."""
    import json
    import shutil

    from .analytics.budgets import parse_budgets
    from .analytics.pricing import Pricing
    from .connectors.github import normalize_host, pat_secret
    from .connectors.slack import TOKEN_SECRET as SLACK_SECRET
    from .keystore import backend_name, get_secret
    from .mcp_config import prepare, refs
    from .settings import github_host

    problems = 0

    def line(label: str, value: str, ok: bool = True) -> None:
        nonlocal problems
        problems += 0 if ok else 1
        print(f"{'  ' if ok else '! '}{label:<12} {value}")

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
    for name in ("claude", "codex", "gh"):
        found = shutil.which(name)
        line(name, found or "not found on PATH", ok=found is not None or name == "gh")
    line("keyring", backend_name())
    settings = None
    if config.db_path.exists():  # a host saved in Setup wins over config.toml
        from .db import open_db
        from .settings import RuntimeSettings

        settings = RuntimeSettings(open_db(config.db_path), config)
    try:
        host = normalize_host(github_host(config, settings))
        stored = "stored" if get_secret(pat_secret(host)) else "not stored"
        line("github", f"{host}: token {stored} in keyring (gh CLI preferred)")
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
    print("All good." if not problems else f"{problems} problem(s) found.")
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
    for line in report_lines(report) + (tool_lines(report) if report.tools else []):
        print(line)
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
    handler = {
        "doctor": doctor,
        "tools": tools,
        "setup": setup_cmd,
        "service": service_cmd,
    }.get(args.command, serve)
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
