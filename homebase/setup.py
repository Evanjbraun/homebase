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
from .collector import CollectorSource, load_collector_config, save_source
from .connectors.github import normalize_host
from .settings import RuntimeSettings

MIN_PYTHON = (3, 11)
# Server name -> what to collect from it. First match wins; the user can edit any of it.
PRESETS: list[tuple[str, dict[str, Any]]] = [
    (
        r"slack",
        {
            "kinds": ["dm", "mention", "announcement"],
            "look_for": "DMs and group DMs to me, @mentions of me, and posts in announcement"
            " channels",
        },
    ),
    (
        r"teams",
        {"kinds": ["chat", "mention"], "look_for": "Teams chats and @mentions waiting on me"},
    ),
    (
        r"calendar",
        {
            "kinds": ["meeting"],
            "window": "upcoming",
            "look_for": "My meetings, with the join link if there is one",
        },
    ),
    (
        r"gmail|outlook|mail|m365|microsoft",
        {
            "kinds": ["email"],
            "look_for": "Inbox email to me that needs a reply or an action. Skip newsletters,"
            " receipts, and automated notifications.",
        },
    ),
    (
        r"jira|linear|asana|servicenow|monday|clickup|trello|shortcut|gitlab|github",
        {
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


def suggest_source(server: str, taken: set[str]) -> dict[str, Any]:
    preset = next((p for pat, p in PRESETS if re.search(pat, server, re.I)), DEFAULT_PRESET)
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
