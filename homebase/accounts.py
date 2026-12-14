"""Which accounts Homebase would use: the claude and codex CLI logins (where AI content
goes) and every GitHub host the gh CLI is logged in to. Read only: these run each
CLI's own status command and never read, print, or store a token."""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass
from typing import Any

from .brain.providers._proc import capture

STATUS_TIMEOUT_S = 20


@dataclass
class AiAccount:
    provider: str  # claude_cli | codex_cli
    installed: bool
    logged_in: bool | None = None  # None: couldn't tell
    summary: str = ""  # one line: who the content goes to
    connectors: bool | None = None  # claude.ai connectors load only with a claude.ai login

    def public(self) -> dict[str, Any]:
        return asdict(self)


def summarize_claude(data: dict[str, Any]) -> AiAccount:
    """From `claude auth status --json` (default JSON output)."""
    if not data.get("loggedIn"):
        return AiAccount("claude_cli", True, False, "not logged in: run `claude` and sign in")
    method = str(data.get("authMethod") or "")
    api = str(data.get("apiProvider") or "")
    who = data.get("email") or "an unknown account"
    org = f", organization {data['orgName']}" if data.get("orgName") else ""
    plan = data.get("subscriptionType") or data.get("planTier")
    claude_ai = "claude" in method.lower() or bool(plan)
    if api and api.lower() not in ("firstparty", "first_party", "anthropic", ""):
        summary = f"{api} (cloud provider account), not a claude.ai login"
        claude_ai = False
    elif claude_ai:
        summary = f"claude.ai{f' ({plan})' if plan else ''} as {who}{org}"
    else:
        summary = f"Anthropic API ({method or 'API key'}){org}"
    return AiAccount("claude_cli", True, True, summary, claude_ai)


async def claude_account(binary: str | None = None) -> AiAccount:
    path = binary or shutil.which("claude")
    if not path:
        return AiAccount("claude_cli", False, None, "`claude` not found on PATH")
    data = _json_in(await capture([path, "auth", "status", "--json"], timeout_s=STATUS_TIMEOUT_S))
    if not isinstance(data, dict):
        return AiAccount("claude_cli", True, None, "couldn't read `claude auth status`")
    return summarize_claude(data)


async def codex_account(binary: str | None = None) -> AiAccount:
    path = binary or shutil.which("codex")
    if not path:
        return AiAccount("codex_cli", False, None, "`codex` not found on PATH")
    out = (await capture([path, "login", "status"], timeout_s=STATUS_TIMEOUT_S)).strip()
    line = next((x.strip() for x in out.splitlines() if x.strip()), "")
    low = line.lower()
    if "not logged in" in low or "logged out" in low:
        return AiAccount("codex_cli", True, False, "not logged in: run `codex login`")
    if "logged in" in low:
        return AiAccount("codex_cli", True, True, line)
    return AiAccount("codex_cli", True, None, line or "couldn't read `codex login status`")


@dataclass
class GhAccount:
    host: str
    login: str
    active: bool
    ok: bool

    def public(self) -> dict[str, Any]:
        return asdict(self)


def parse_gh_hosts(data: Any) -> list[GhAccount]:
    """From `gh auth status --json hosts`: every account on every host."""
    out: list[GhAccount] = []
    hosts = data.get("hosts") if isinstance(data, dict) else None
    for host, accounts in (hosts or {}).items():
        for a in accounts if isinstance(accounts, list) else []:
            if not isinstance(a, dict):
                continue
            out.append(
                GhAccount(
                    str(a.get("host") or host),
                    str(a.get("login") or "?"),
                    bool(a.get("active")),
                    a.get("state") == "success",
                )
            )
    return sorted(out, key=lambda a: (a.host != "github.com", a.host, not a.active, a.login))


async def gh_accounts(binary: str | None = None) -> tuple[list[GhAccount], str | None]:
    """(accounts, problem). Never passes --show-token."""
    path = binary or shutil.which("gh")
    if not path:
        return [], "`gh` not found on PATH"
    data = _json_in(
        await capture([path, "auth", "status", "--json", "hosts"], timeout_s=STATUS_TIMEOUT_S)
    )
    if data is None:
        return [], "this gh version can't report hosts as JSON; update gh"
    accounts = parse_gh_hosts(data)
    return accounts, None if accounts else "gh isn't logged in to any host: run `gh auth login`"


def default_gh_host(accounts: list[GhAccount], current: str | None = None) -> str:
    """The host to suggest: the configured one, else the only logged-in host, else
    github.com."""
    if current:
        return current
    hosts = sorted({a.host for a in accounts if a.ok})
    return hosts[0] if len(hosts) == 1 else "github.com"


def _json_in(out: str) -> Any:
    """The JSON object in a CLI's output (anything before its first `{` is ignored)."""
    start = out.find("{")
    try:
        return json.loads(out[start:]) if start >= 0 else None
    except ValueError:
        return None
