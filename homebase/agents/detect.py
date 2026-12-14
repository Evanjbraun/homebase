"""Find running Claude Code / Codex CLI sessions with psutil (observe only).

Rules, verified against real process trees on Windows:
- Claude Code runs as `claude(.exe)` (native) or `node .../@anthropic-ai/claude-code/cli.js`.
  The native launcher can re-exec itself, so a claude child of a claude parent is the
  same session.
- Codex runs as `node .../@openai/codex/bin/codex.js` with a native `codex(.exe)` child.
  Background helpers (app-server daemons, code-mode host, MCP servers) aren't sessions.
- Headless runs (`claude -p`, `codex exec`), including Homebase's own jobs, are skipped.
- Shells spawned by an agent often contain "claude" in their command line; matching is
  on the executable or CLI script, never on a substring of arbitrary arguments.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

HEADLESS_ARGS = {"-p", "--print"}
HELPER_PATTERNS = ("app-server", "code-mode-host", "mcp-server", "mcp_server", "--listen")
TERMINALS = {
    "windowsterminal.exe": "Windows Terminal",
    "code.exe": "VS Code",
    "code": "VS Code",
    "cursor.exe": "Cursor",
    "cursor": "Cursor",
    "powershell.exe": "PowerShell",
    "pwsh.exe": "PowerShell",
    "pwsh": "PowerShell",
    "cmd.exe": "Command Prompt",
    "bash.exe": "Git Bash",
    "bash": "bash",
    "zsh": "zsh",
    "fish": "fish",
    "iterm2": "iTerm2",
    "terminal": "Terminal",
    "alacritty": "Alacritty",
    "kitty": "kitty",
    "wezterm-gui": "WezTerm",
    "wezterm-gui.exe": "WezTerm",
    "tmux": "tmux",
    "gnome-terminal-server": "GNOME Terminal",
    "konsole": "Konsole",
    "idea64.exe": "JetBrains",
    "explorer.exe": "Explorer",
}


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    name: str
    cmdline: tuple[str, ...]
    create_time: float


@dataclass
class DetectedSession:
    provider: str  # claude_code | codex
    pid: int
    cmdline: str
    cwd: str | None
    started_at: datetime
    parent_app: str | None
    session_ref: str | None  # from --resume <id>, when present

    @property
    def id(self) -> str:
        return f"detected:{self.provider}:{self.pid}:{int(self.started_at.timestamp())}"


def _base(name: str) -> str:
    return re.split(r"[\\/]", name)[-1].lower()  # either separator, on any OS


def classify(name: str, cmdline: tuple[str, ...]) -> str | None:
    """Return 'claude_code' / 'codex' for an agent CLI process, else None."""
    exe = _base(name)
    joined = " ".join(cmdline).replace("\\", "/").lower()
    if exe in ("claude", "claude.exe"):
        provider = "claude_code"
    elif exe in ("codex", "codex.exe"):
        provider = "codex"
    elif exe in ("node", "node.exe", "bun", "bun.exe"):
        if "@anthropic-ai/claude-code" in joined:
            provider = "claude_code"
        elif "@openai/codex" in joined:
            provider = "codex"
        else:
            return None
    else:
        return None
    args = [a.lower() for a in cmdline[1:]]
    if any(p in joined for p in HELPER_PATTERNS):
        return None
    if provider == "claude_code" and HEADLESS_ARGS & set(args):
        return None
    if provider == "codex" and "exec" in args[:3]:  # `codex exec`, possibly after a script path
        return None
    return provider


def resume_ref(cmdline: tuple[str, ...]) -> str | None:
    args = list(cmdline)
    for flag in ("--resume", "-r"):
        if flag in args and args.index(flag) + 1 < len(args):
            nxt = args[args.index(flag) + 1]
            if re.fullmatch(r"[0-9a-fA-F-]{8,}", nxt):
                return nxt
    if "resume" in args:  # codex resume <id>
        i = args.index("resume")
        if i + 1 < len(args) and re.fullmatch(r"[0-9a-fA-F-]{8,}", args[i + 1]):
            return args[i + 1]
    return None


def collapse(procs: dict[int, Proc], agents: dict[int, str]) -> dict[int, int]:
    """Map each agent pid to the top-most agent pid of the same provider in its chain."""
    roots: dict[int, int] = {}
    for pid, provider in agents.items():
        top, cur = pid, procs[pid].ppid
        seen = {pid}
        while cur in agents and agents[cur] == provider and cur not in seen:
            top = cur
            seen.add(cur)
            cur = procs[cur].ppid if cur in procs else -1
        roots[pid] = top
    return roots


def parent_app(procs: dict[int, Proc], pid: int) -> str | None:
    cur, hops = procs[pid].ppid, 0
    first: str | None = None
    while cur in procs and hops < 12:
        name = _base(procs[cur].name)
        if classify(procs[cur].name, procs[cur].cmdline) is None and name not in (
            "node",
            "node.exe",
            "conhost.exe",
            "openconsole.exe",
        ):
            label = TERMINALS.get(name)
            if first is None:
                first = label or procs[cur].name
            if label == "Explorer":
                return first  # launched from the Start menu: the shell is the useful answer
            if label and label not in (
                "PowerShell",
                "Command Prompt",
                "Git Bash",
                "bash",
                "zsh",
                "fish",
            ):
                return label  # prefer the host app (VS Code, Windows Terminal) over the shell
        cur, hops = procs[cur].ppid, hops + 1
    return first


def scan(psutil_mod: Any = None) -> list[DetectedSession]:
    """One pass over the process table. Pure apart from psutil, for testability."""
    if psutil_mod is None:
        import psutil

        psutil_mod = psutil

    procs: dict[int, Proc] = {}
    for p in psutil_mod.process_iter(["pid", "ppid", "name", "cmdline", "create_time"]):
        info = p.info
        try:
            procs[info["pid"]] = Proc(
                info["pid"],
                info["ppid"] or 0,
                info["name"] or "",
                tuple(info["cmdline"] or ()),
                info["create_time"] or 0.0,
            )
        except (TypeError, KeyError):
            continue
    agents = {pid: prov for pid, p in procs.items() if (prov := classify(p.name, p.cmdline))}
    roots = collapse(procs, agents)

    sessions: dict[int, DetectedSession] = {}
    for pid, root in roots.items():
        p = procs[pid]
        if root in sessions:
            s = sessions[root]  # merge: the richer command line wins (child re-exec has args)
            if len(p.cmdline) > len(s.cmdline.split()):
                s.cmdline = " ".join(p.cmdline)
                s.session_ref = s.session_ref or resume_ref(p.cmdline)
            continue
        rp = procs[root]
        try:
            cwd = psutil_mod.Process(root).cwd()
        except Exception:  # access denied / exited; still count it, honestly without cwd
            cwd = None
        sessions[root] = DetectedSession(
            provider=agents[pid],
            pid=root,
            cmdline=" ".join(p.cmdline),
            cwd=cwd,
            started_at=datetime.fromtimestamp(rp.create_time, UTC),
            parent_app=parent_app(procs, root),
            session_ref=resume_ref(p.cmdline),
        )
    return sorted(sessions.values(), key=lambda s: s.started_at)
