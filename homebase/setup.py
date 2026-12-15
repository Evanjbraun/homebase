"""First-run setup, shared by `homebase setup` (terminal) and the Setup page (browser):
check Python, show which accounts AI content goes to, find GitHub hosts, import MCP
servers you choose, scan them, and save the sources you pick (SQLite, so they last past
setup; config.toml stays yours to edit by hand)."""

from __future__ import annotations

import re
import sqlite3
import sys
from typing import Any

from . import store
from .collector import (
    CollectorConfig,
    CollectorSource,
    effective_config,
    load_collector_config,
    pretty_server,
    save_source,
)
from .connectors.github import normalize_host
from .settings import RuntimeSettings

MIN_PYTHON = (3, 11)
# Server name -> what to collect from it. First match wins; the user can edit any of it.
# "suggested": it carries messages or work for you (chat, email, meetings, tickets,
# incidents), so Setup suggests it. The rest are listed, not suggested.
PRESETS: list[tuple[str, dict[str, Any]]] = [
    (
        r"slack",
        {
            "suggested": True,
            "kinds": ["dm", "mention", "announcement"],
            "look_for": "DMs and group DMs to me, @mentions of me, and posts in announcement"
            " channels",
        },
    ),
    (
        r"teams",
        {
            "suggested": True,
            "kinds": ["chat", "mention"],
            "look_for": "Teams chats and @mentions waiting on me",
        },
    ),
    (
        r"calendar",
        {
            "suggested": True,
            "kinds": ["meeting"],
            "window": "upcoming",
            "look_for": "My meetings, with the join link if there is one",
        },
    ),
    (
        r"gmail|outlook|mail|m365|microsoft",
        {
            "suggested": True,
            "kinds": ["email"],
            "look_for": "Inbox email to me that needs a reply or an action. Skip newsletters,"
            " receipts, and automated notifications.",
        },
    ),
    (
        r"pagerduty|opsgenie|incident|firehydrant|rootly",
        {
            "suggested": True,
            "kinds": ["ticket"],
            "look_for": "Incidents assigned to me or paging my team: newly triggered, escalated,"
            " or still open",
        },
    ),
    (
        r"jira|atlassian|linear|asana|servicenow|monday|clickup|trello|shortcut|gitlab|github",
        {
            "suggested": True,
            "kinds": ["ticket", "mention"],
            "look_for": "Issues and tickets assigned to me, and comments that mention me",
        },
    ),
    (
        r"notion|confluence|docs|drive|sharepoint",
        {
            "kinds": ["mention"],
            "look_for": "Pages and documents that mention me or were shared with me",
        },
    ),
]
DEFAULT_PRESET: dict[str, Any] = {
    "kinds": ["dm", "mention", "email", "ticket", "other"],
    "look_for": "Anything new that is addressed to me or needs an action from me",
}


def python_report(
    executable: str | None = None, version: tuple[int, ...] | None = None
) -> dict[str, Any]:
    exe = executable or sys.executable
    v = version or sys.version_info[:3]
    low = exe.replace("\\", "/").lower()
    if "/uv/tools/" in low or "/uv/tool/" in low:
        method, upgrade = "uv tool", "uv tool upgrade homebase"
    elif "/pipx/" in low:
        method, upgrade = "pipx", "pipx upgrade homebase"
    elif sys.prefix != sys.base_prefix:
        method, upgrade = "virtual environment", "pip install -U <your homebase source>"
    else:
        method, upgrade = "system Python", "pip install -U <your homebase source>"
    return {
        "version": ".".join(str(x) for x in v),
        "ok": tuple(v[:2]) >= MIN_PYTHON,
        "required": ".".join(str(x) for x in MIN_PYTHON),
        "executable": exe,
        "install_method": method,
        "upgrade": upgrade,
    }


def source_name(server: str, taken: set[str]) -> str:
    base = re.sub(r"^claude_ai_", "", server).lower()
    base = re.sub(r"[^a-z0-9_-]+", "-", base).strip("-_")[:36] or "source"
    if not base[0].isalnum():
        base = "s" + base
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def _preset(server: str) -> dict[str, Any]:
    return next((p for pat, p in PRESETS if re.search(pat, server, re.I)), DEFAULT_PRESET)


def is_suggested(server: str) -> bool:
    """Whether Setup suggests reading this connector: it carries messages or work."""
    return bool(_preset(server).get("suggested"))


def suggest_source(server: str, taken: set[str]) -> dict[str, Any]:
    preset = _preset(server)
    return {
        "name": source_name(server, taken),
        "servers": [server],
        "kinds": list(preset["kinds"]),
        "window": preset.get("window", "new"),
        "look_for": preset["look_for"],
    }


def apply(
    conn: sqlite3.Connection,
    settings: RuntimeSettings,
    raw: dict[str, Any],
    *,
    sources: list[dict[str, Any]] | None = None,
    github: dict[str, Any] | None = None,
) -> list[CollectorSource]:
    """Save setup choices in SQLite, all or nothing: sources (turned on) and the GitHub
    host and switch. config.toml is left alone: it's yours to edit by hand."""
    from_config = {s.name for s in load_collector_config(raw).sources}
    saved: list[CollectorSource] = []
    conn.execute("BEGIN")
    try:
        for entry in sources or []:
            if str(entry.get("name")) in from_config:
                raise ValueError(f"source {entry.get('name')!r} is defined in config.toml")
            src = save_source(conn, entry)
            store.set_connector_enabled(conn, src.id, True)
            saved.append(src)
        if github and "host" in github:
            settings.set("connectors.github.host", normalize_host(github["host"]))
        if github and github.get("enabled") is not None:
            store.set_connector_enabled(conn, "github", bool(github["enabled"]))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return saved


# ---------------------------------------------------------------- one connector's switch


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_server(names: list[str], query: str) -> str | None:
    """The connector a person means: its name (claude_ai_Slack), its label (Slack), or
    part of its name, if only one matches."""
    q = _norm(query)
    if not q:
        return None
    for n in names:
        if q in (_norm(n), _norm(pretty_server(n))):
            return n
    partial = [n for n in names if q in _norm(n)]
    return partial[0] if len(partial) == 1 else None


def ui_sources(cfg: CollectorConfig) -> dict[str, CollectorSource]:
    """Server -> the UI source that reads just it: its on/off switch."""
    out: dict[str, CollectorSource] = {}
    for src in cfg.sources:
        if src.origin == "ui" and len(src.servers) == 1 and not src.tools:
            out.setdefault(src.servers[0], src)
    return out


def switch_server(
    conn: sqlite3.Connection, settings: RuntimeSettings, raw: dict[str, Any], server: str, on: bool
) -> str | None:
    """A Claude connector's on/off switch. On makes (or re-enables) a source for it and
    turns reading on; off pauses it. Returns the source's name, or None if it has none."""
    cfg = effective_config(raw, conn, settings.get("collector.enabled"))
    src = ui_sources(cfg).get(server)
    if src is None and on:
        src = save_source(conn, suggest_source(server, {s.name for s in cfg.sources}))
    if src is None:
        return None
    store.set_connector_enabled(conn, src.id, on)
    if on and not cfg.enabled:
        settings.set("collector.enabled", True)
    return src.name
