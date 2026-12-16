"""`homebase setup`: the terminal version of the Setup page. Nothing is saved without
asking, and Ctrl+C quits at any point. Choices are saved in Homebase's database, so a
running Homebase picks them up within seconds and they last past setup."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from . import accounts, agent_brief, mcp_config, profile, service, setup
from .brain.providers.claude_cli import MCP_WAIT_S
from .collector import classify_tool, effective_config, known_tools, pretty_server, tool_server
from .scan import ScanReport, report_lines
from .settings import Config, RuntimeSettings, github_host

Ask = Callable[[str], str]
Out = Callable[[str], None]
GhResult = tuple[list[accounts.GhAccount], str | None]


def _pick(ask: Ask, prompt: str, n: int, default: str) -> list[int]:
    """'1,3' / 'all' / 'none' -> zero-based indexes. Re-asks on bad input."""
    while True:
        raw = (ask(f"{prompt} (e.g. 1,2 · all · none) [{default}]: ").strip() or default).lower()
        if raw == "all":
            return list(range(n))
        if raw in ("none", "no", "n", "-"):
            return []
        try:
            picked = sorted({int(x) - 1 for x in raw.replace(" ", "").split(",") if x})
        except ValueError:
            continue
        if all(0 <= i < n for i in picked):
            return picked


def _yes(ask: Ask, prompt: str, default: bool) -> bool:
    raw = ask(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not raw else raw.startswith("y")


@dataclass
class Wizard:
    config: Config
    conn: sqlite3.Connection
    settings: RuntimeSettings
    ask: Ask
    out: Out

    def yes(self, prompt: str, default: bool) -> bool:
        return _yes(self.ask, prompt, default)

    def python(self) -> None:
        py = setup.python_report()
        self.out("1. Python")
        self.out(f"   {'✓' if py['ok'] else '!'} Python {py['version']} (needs {py['required']}+)")
        self.out(f"   installed with {py['install_method']}; upgrade with: {py['upgrade']}")
        self.out(f"   data folder: {self.config.data_dir}\n")

    def ai_accounts(self, c: accounts.AiAccount, x: accounts.AiAccount) -> None:
        self.out("2. AI accounts: where AI content goes")
        self.out(f"   claude: {c.summary}")
        self.out(f"   codex : {x.summary}")
        provider = self.settings.get("ai.default_provider")
        who = c.summary if provider == "claude_cli" else x.summary
        self.out(f"   Homebase's AI jobs use {provider}: content they read goes to {who}.")
        if c.connectors is False:
            self.out("   ! claude.ai connectors load only with a claude.ai login.")
        self.out("")

    def github(self, found: list[accounts.GhAccount], problem: str | None) -> dict[str, Any] | None:
        self.out(
            "3. GitHub (optional: a built-in connector, under Advanced on the Connectors page)"
        )
        for a in found:
            flag = "" if a.ok else " (needs `gh auth login` again)"
            self.out(f"   {a.host}: {a.login}{' (active)' if a.active else ''}{flag}")
        if problem:
            self.out(f"   {problem}")
        current = github_host(self.config, self.settings)
        self.out("")
        if not (found or current):
            return None
        suggested = accounts.default_gh_host(found, current)
        host = self.ask(f"   Host for the GitHub connector [{suggested}]: ").strip() or suggested
        return {"host": host, "enabled": self.yes("   Turn the GitHub connector on?", False)}

    def imports(self, candidates: list[mcp_config.FoundServer]) -> list[mcp_config.ImportPlan]:
        self.out("4. MCP servers you set up for Claude Code or Claude Desktop")
        if not candidates:
            self.out("   None that Homebase doesn't already have.\n")
            return []
        self.out("   They're in your own Claude settings, which the collector doesn't load (so an")
        self.out("   allow rule there can't widen what it may call). Import the ones to read;")
        self.out("   secrets are never copied into Homebase's files.")
        for i, f in enumerate(candidates, 1):
            secrets = f.secret_fields()
            extra = f"  secrets: {', '.join(secrets)}" if secrets else ""
            self.out(f"   [{i}] {f.name:<28} {f.scope}{extra}")
        picked = _pick(self.ask, "   Import which?", len(candidates), "none")
        if not picked:
            self.out("")
            return []
        answer = self.ask(
            "   Secrets go to the OS [k]eyring, or you set [e]nvironment variables? [k]: "
        )
        mode: mcp_config.Mode = "env" if answer.strip().lower().startswith("e") else "keyring"
        plans: list[mcp_config.ImportPlan] = []
        for i in picked:
            if any(p.name == candidates[i].name for p in plans):
                self.out(
                    f"   {candidates[i].name}: two servers have this name; importing the first"
                )
                continue
            plans.append(mcp_config.plan_import(candidates[i], mode))
        self.out("")
        return plans

    def connectors(self, report: ScanReport | None) -> list[dict[str, Any]]:
        existing = effective_config(
            self.config.raw, self.conn, self.settings.get("collector.enabled")
        )
        taken = {s.name for s in existing.sources}
        used = {x for s in existing.sources for x in s.servers}
        tools = report.tools if report is not None else (known_tools(self.conn) or [])
        ready = sorted({tool_server(t) for t in tools if classify_tool(t)[0] == "read"} - used)
        self.out("6. Which Claude connectors should Homebase read?")
        if not ready:
            self.out(
                "   No new connectors with read tools. Turn them on later on the Connectors page.\n"
            )
            return []
        # Suggested connectors (messages and work) first, and picked by default.
        ready.sort(key=lambda n: not setup.is_suggested(n))
        suggestions: list[dict[str, Any]] = []
        picked: list[str] = []
        for name in ready:
            sug = setup.suggest_source(name, taken | {s["name"] for s in suggestions})
            suggestions.append(sug)
            mark = "  (suggested)" if setup.is_suggested(name) else ""
            if mark:
                picked.append(str(len(suggestions)))
            self.out(
                f"   [{len(suggestions)}] {pretty_server(name):<28} {', '.join(sug['kinds'])}{mark}"
            )
        chosen = []
        default = ",".join(picked) or "none"
        for i in _pick(self.ask, "   Turn on which?", len(suggestions), default):
            sug = suggestions[i]
            look = self.ask(f"   {sug['name']}: what to look for [{sug['look_for']}]: ").strip()
            chosen.append({**sug, "look_for": look or sug["look_for"]})
        self.out("")
        return chosen

    def save(
        self,
        chosen: list[dict[str, Any]],
        github: dict[str, Any] | None,
        plans: list[Any],
        me: profile.Found,
    ) -> None:
        mcp_path = self.config.data_dir / mcp_config.FILE
        profile_path = self.config.data_dir / profile.FILE
        _, me_labels = profile.add_me(profile.read(profile_path), me)
        if not (chosen or github or plans or me_labels):
            self.out("Nothing to save.")
            return
        self.out("7. Save:")
        for s in chosen:
            self.out(f"   + read {', '.join(s['servers'])} as {s['name']}")
        if github:
            state = "on" if github["enabled"] else "off"
            self.out(f"   + GitHub connector: host {github['host']}, {state}")
        for p in plans:
            self.out(f"   + import MCP server {p.name} into {mcp_path.name}")
        if me_labels:
            self.out(f"   + {', '.join(me_labels)} in profile.md (who you are)")
        if not self.yes("   Save it?", True):
            self.out("   Nothing saved.")
            return
        for line in mcp_config.apply_import(mcp_path, plans) if plans else []:
            self.out(f"   {line}")
        setup.apply(self.conn, self.settings, self.config.raw, sources=chosen, github=github)
        profile.save_me(profile_path, me)
        self.settings.set("setup.done", True)
        self.out("   Saved. A running Homebase picks this up within seconds.")
        if chosen:
            self.out("   The first read runs right away. It also adds your name and your id in")
            self.out("   each connector to profile.md, so Homebase knows what's meant for you.")

    def brief(self) -> None:
        try:
            b = agent_brief.refresh(self.conn, self.config, self.settings)
            self.out(f"   Agent brief: {b.path} ({b.words} words; link it on the Settings page)")
        except agent_brief.BriefError as exc:
            self.out(f"   ! agent brief not updated: {exc}")
        self.out("")


def run_wizard(
    config: Config,
    conn: sqlite3.Connection,
    *,
    port: int,
    ask: Ask = input,
    out: Out = print,
    claude: Callable[[], Coroutine[Any, Any, accounts.AiAccount]] = accounts.claude_account,
    codex: Callable[[], Coroutine[Any, Any, accounts.AiAccount]] = accounts.codex_account,
    gh: Callable[[], Coroutine[Any, Any, GhResult]] = accounts.gh_accounts,
    found: Callable[[], list[mcp_config.FoundServer]] = mcp_config.find_servers,
    scan: Callable[[], Coroutine[Any, Any, ScanReport]] | None = None,
    wait_s: float = MCP_WAIT_S,
    install_service: Callable[[], tuple[bool, list[str]]] | None = None,
    service_installed: Callable[[], bool] = service.installed,
) -> int:
    settings = RuntimeSettings(conn, config)
    w = Wizard(config, conn, settings, ask, out)
    out("Homebase setup")
    out("Nothing is saved without asking you first. Ctrl+C quits.\n")
    w.python()
    c, x = asyncio.run(claude()), asyncio.run(codex())
    w.ai_accounts(c, x)
    gh_found, problem = asyncio.run(gh())
    agent_brief.remember_accounts(settings, c, x, gh_found)
    github = w.github(gh_found, problem)

    mcp_path = config.data_dir / mcp_config.FILE
    try:
        have = set(mcp_config.load(mcp_path))
    except ValueError as exc:
        out(f"! {mcp_path} isn't valid JSON ({exc}); fix it, then run setup again.")
        return 1
    plans = w.imports([f for f in found() if f.name not in have])

    out(f"5. Find your Claude connectors: one small Haiku call; waits up to {wait_s:g} s")
    report: ScanReport | None = None
    if scan is not None and w.yes("   Run the scan now?", True):
        if plans and w.yes(
            f"   Import the {len(plans)} server(s) first, so the scan sees them?", True
        ):
            for line in mcp_config.apply_import(mcp_path, plans):
                out(f"   {line}")
            plans = []
        report = asyncio.run(scan())
        for line in report_lines(report):
            out("   " + line)
    out("")

    w.save(w.connectors(report), github, plans, profile.github_me(gh_found))
    w.brief()

    if install_service is not None and not service_installed():
        out("8. Keep it running: started from a terminal, Homebase stops when the terminal closes.")
        if w.yes(
            "   Install the login service (starts at login, survives closed terminals)?", True
        ):
            ok, lines = install_service()
            for line in lines:
                out(f"   {line}")
            if not ok:
                return 1
            out(f"Done. Open http://127.0.0.1:{port}/")
            return 0
    out(f"Done. Start Homebase with `homebase`, then open http://127.0.0.1:{port}/")
    return 0
