"""CLI entry: `python -m homebase [--demo] [--port N]` and `python -m homebase doctor`."""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

from . import __version__
from .security import new_token
from .settings import load_config

DEFAULT_PORT = 8765


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="homebase", description="Local-first action center.")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "doctor", "tools"])
    p.add_argument("--demo", action="store_true", help="fake connector + data, no accounts")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--data-dir", type=Path, default=None)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--version", action="version", version=f"homebase {__version__}")
    return p.parse_args(argv)


def doctor(args: argparse.Namespace) -> int:
    """Environment report. Never prints secrets: only whether they exist."""
    import json
    import shutil

    from .analytics.budgets import parse_budgets
    from .analytics.pricing import Pricing
    from .connectors.github import PAT_SECRET
    from .connectors.slack import TOKEN_SECRET as SLACK_SECRET
    from .keystore import backend_name, get_secret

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
    line(
        "github",
        f"token {'stored' if get_secret(PAT_SECRET) else 'not stored'} in keyring"
        " (gh CLI preferred)",
    )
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
    """List the MCP tools the agent collector can see, and which ones it would refuse."""
    import asyncio

    from .brain.providers.base import ProviderError
    from .brain.providers.claude_cli import ClaudeCLI
    from .collector import TOOLS_CACHE, discover_tools, save_tool_cache, tool_server, write_word

    config = load_config(args.data_dir)
    mcp = config.data_dir / "mcp.json"
    print("Asking the claude CLI which tools it loads (one small Haiku call, no tools run)...")
    try:
        run = asyncio.run(discover_tools(ClaudeCLI(), mcp if mcp.exists() else None))
    except ProviderError as exc:
        print(f"! {exc.kind}: {exc}")
        return 1
    if run.mcp_servers:
        print("\nMCP servers:")
        for name, status in sorted(run.mcp_servers.items()):
            print(f"  {'  ' if status == 'connected' else '! '}{name:<36} {status}")
    if run.available_tools is None:
        print("! this claude version didn't report its tools")
        return 1
    save_tool_cache(config.data_dir / TOOLS_CACHE, run)
    found = sorted(t for t in run.available_tools if t.startswith("mcp__"))
    by_server: dict[str, list[str]] = {}
    for t in found:
        by_server.setdefault(tool_server(t), []).append(t)
    print("\nBy server. Put a server name in `servers = [...]`; the agent gets its read tools.")
    for server, tools in sorted(by_server.items()):
        print(f"\n  {server}")
        for t in tools:
            verb = write_word(t)
            print(f"    {'refused' if verb else 'read   '}  {t}" + (f"  ({verb})" if verb else ""))
    if not found:
        print("  (no MCP tools loaded)")
    return 0


def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .server import create_app

    config = load_config(args.data_dir, demo=args.demo)
    if config.demo:
        # Fresh fake data each demo run; never touches the real database.
        for suffix in ("", "-wal", "-shm"):
            Path(str(config.db_path) + suffix).unlink(missing_ok=True)
    app = create_app(config, token=new_token(), port=args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Homebase {__version__} {'(demo) ' if config.demo else ''}at {url}")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if args.command == "doctor":
        return doctor(args)
    return tools(args) if args.command == "tools" else serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
