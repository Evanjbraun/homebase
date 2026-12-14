"""Data dir resolution, config.toml loading, and DB-backed runtime settings."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CARD_ORDER = [
    "brief",
    "dms",
    "email",
    "actions",
    "announcements",
    "news",
    "next_up",
    "code",
    "agents",
    "spend",
]


def default_data_dir() -> Path:
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "homebase"
    return Path.home() / ".homebase"


@dataclass
class Config:
    data_dir: Path
    demo: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        # Demo mode gets its own DB so fake data never mixes with real data.
        return self.data_dir / ("demo.db" if self.demo else "homebase.db")

    @property
    def cards(self) -> dict[str, Any]:
        cards = dict(self.raw.get("cards", {}))
        cards.setdefault("order", DEFAULT_CARD_ORDER)
        cards.setdefault("max_height_px", 420)
        return cards


def load_config(data_dir: Path | None = None, *, demo: bool = False) -> Config:
    data_dir = data_dir or default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    raw: dict[str, Any] = {}
    cfg_file = data_dir / "config.toml"
    if cfg_file.exists():
        raw = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
    return Config(data_dir=data_dir, demo=demo, raw=raw)


# Runtime settings: config.toml supplies the starting value, the UI can override
# it (stored in the settings table). Types are enforced from these defaults.
RUNTIME_DEFAULTS: dict[str, Any] = {
    "ai.kill_switch": False,
    "ai.default_provider": "claude_cli",
    "ai.max_runs_per_hour": 12,
    "ai.max_runs_per_day": 80,
    "ai.max_concurrent": 1,
    "ai.timeout_s": 300,
    "ai.redact_patterns": [r"\b\d{3}-\d{2}-\d{4}\b"],
    "triage.batch_size": 25,
    "hours.working": "08:00-18:00",
    "hours.quiet": "18:00-08:00",
    "hours.timezone": "",
    "hours.working_only": False,
    "cards.order": DEFAULT_CARD_ORDER,
    "cards.hidden": [],
    "cards.max_height_px": 420,
    "notify.enabled": False,
    "notify.p0": True,
    "notify.agents": True,
    "email.view": "important",
    "email.provider": "all",
    "setup.done": False,  # the first-run Setup page was finished or dismissed
    "collector.enabled": None,  # None: follow config.toml [collector] enabled (default on)
    "brief.notes": "",  # your section of the agent brief (agents.md)
    "brief.written": "",  # the notes as last written to agents.md (to spot edits there)
    "brief.facts": {},  # account summaries seen by Setup, for the brief
}
_CONFIG_PATHS = {"triage.batch_size": ("jobs", "triage", "batch_size")}
_HOURS_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")


def _from_config(raw: dict[str, Any], key: str) -> Any:
    path = _CONFIG_PATHS.get(key, tuple(key.split(".")))
    node: Any = raw
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _coerce(key: str, value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true/false")
    elif isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
    elif isinstance(default, str):
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        if key in ("hours.working", "hours.quiet") and value and not _HOURS_RE.match(value):
            raise ValueError(f"{key} must look like 08:00-18:00")
    elif isinstance(default, list):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{key} must be a list of strings")
        for v in value:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"{key}: bad regex {v!r}: {exc}") from None
    return value


class RuntimeSettings:
    def __init__(self, conn: sqlite3.Connection, config: Config) -> None:
        self._conn = conn
        self._config = config

    def _base(self, key: str) -> Any:
        default = RUNTIME_DEFAULTS[key]
        if self._config.demo and key == "ai.default_provider":
            return "fake"
        v = _from_config(self._config.raw, key)
        return default if v is None else _coerce(key, v, default)

    def get(self, key: str) -> Any:
        if key.startswith("connectors."):
            return self._connector_setting(key)
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else self._base(key)

    def set(self, key: str, value: Any) -> None:
        if key == "collector.enabled" and not isinstance(value, bool):
            raise ValueError("collector.enabled must be true/false")
        if key.startswith("connectors.") and key.endswith(".ai_allowed"):
            _coerce(key, value, True)
        elif key == "connectors.msgraph.email_only":
            _coerce(key, value, False)
        elif key in (
            "connectors.msgraph.client_id",
            "connectors.msgraph.tenant",
            "connectors.gmail.client_id",
            "connectors.github.host",
        ):
            _coerce(key, value, "")
        elif key in RUNTIME_DEFAULTS:
            _coerce(key, value, RUNTIME_DEFAULTS[key])
        else:
            raise KeyError(key)
        if key == "email.view" and value not in ("important", "all"):
            raise ValueError("email.view must be important or all")
        if key == "email.provider" and value not in ("all", "gmail", "outlook", "mcp"):
            raise ValueError("email.provider must be all, gmail, outlook, or mcp")
        if key in ("cards.order", "cards.hidden"):
            unknown = set(value) - set(DEFAULT_CARD_ORDER)
            if unknown or len(set(value)) != len(value):
                raise ValueError(f"{key}: unknown or repeated cards {sorted(unknown)}")
        if key == "cards.max_height_px" and not 160 <= value <= 2000:
            raise ValueError("cards.max_height_px must be between 160 and 2000")
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    def _connector_setting(self, key: str) -> Any:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row:
            return json.loads(row["value"])
        _, cid, name = key.split(".", 2)
        v = (self._config.raw.get("connectors", {}).get(cid) or {}).get(name)
        return True if v is None and name == "ai_allowed" else v

    def all(self) -> dict[str, Any]:
        out = {k: self.get(k) for k in RUNTIME_DEFAULTS}
        for row in self._conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'connectors.%'"
        ):
            out[row["key"]] = json.loads(row["value"])
        return out


def github_host(config: Config, settings: RuntimeSettings | None = None) -> str | None:
    """The GitHub host: saved from Setup or the GitHub card, else config.toml."""
    saved = settings.get("connectors.github.host") if settings is not None else None
    return saved or ((config.raw.get("connectors") or {}).get("github") or {}).get("host")


# Items carry their product source; AI permission is set per connector.
SOURCE_TO_CONNECTOR = {"outlook": "msgraph", "teams": "msgraph"}


def ai_allowed_for_source(settings: RuntimeSettings, source: str) -> bool:
    cid = SOURCE_TO_CONNECTOR.get(source, source)
    return bool(settings.get(f"connectors.{cid}.ai_allowed"))


PROFILE_TEMPLATE = """# About me

<!-- Homebase includes this file in triage and digest prompts. Edit freely. -->

- Role:
- Team:
- Manager:
- VIPs (always important):
- Current projects:
- Working hours:
"""

DEMO_PROFILE = """# About me
- Role: Senior engineer, platform team
- Manager: Dana Ortiz
- VIPs: Dana Ortiz, Priya Shah
- Current projects: Q1 roadmap, auth client migration, public API rate limiting
- Working hours: 08:00-18:00 America/New_York
"""


def load_profile(config: Config) -> str:
    if config.demo:
        return DEMO_PROFILE
    path = config.data_dir / "profile.md"
    if not path.exists():
        path.write_text(PROFILE_TEMPLATE, encoding="utf-8")
    return path.read_text(encoding="utf-8")
