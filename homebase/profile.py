"""profile.md: what the user tells Homebase about themselves. Triage, the collector, the
digest, and the agent brief all read it.

Its Me section holds the user's name and their id in each connector. The collector fills
it in the first time it reads a source, and Setup adds the gh logins. Homebase only adds
lines: a line the user wrote or fixed is never changed. Every value is checked to be a
plain name, id, or email, because the file is later read as the user's own words.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from .accounts import GhAccount
from .settings import Config

log = logging.getLogger("homebase.profile")

FILE = "profile.md"
ME_HEADING = "## Me"
ME_NOTE = (
    "<!-- Homebase adds your name and your id in each connector here the first time it"
    " reads one. It only adds lines; fix any that are wrong. -->"
)

TEMPLATE = f"""# About me

<!-- Homebase includes this file in triage and digest prompts. Edit freely. -->

- Role:
- Team:
- Manager:
- VIPs (always important):
- Current projects:
- Working hours:

{ME_HEADING}

{ME_NOTE}
"""

DEMO = """# About me
- Role: Senior engineer, platform team
- Manager: Dana Ortiz
- VIPs: Dana Ortiz, Priya Shah
- Current projects: Q1 roadmap, auth client migration, public API rate limiting
- Working hours: 08:00-18:00 America/New_York
"""

_LINE = re.compile(r"^\s*-\s*([^:\n]+):[ \t]*(.*?)\s*$")
_NAME = re.compile(r"[\w .'-]+")
_TOKEN = re.compile(r"[\w.@+:-]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_HOST = re.compile(r"[\w.-]+")

Found = Mapping[str, Mapping[str, str | None]]  # label -> {"name", "id", "email"}


def load(config: Config) -> str:
    if config.demo:
        return DEMO
    path = config.data_dir / FILE
    if not path.exists():
        path.write_text(TEMPLATE, encoding="utf-8")
    return path.read_text(encoding="utf-8")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else TEMPLATE


def filled(text: str) -> set[str]:
    """Lowercased labels of `- Label: value` lines that have a value."""
    out = set()
    for line in text.splitlines():
        m = _LINE.match(line)
        if m and m.group(2):
            out.add(m.group(1).strip().lower())
    return out


def clean_name(value: str | None) -> str | None:
    s = " ".join(str(value or "").split())
    ok = s and len(s) <= 60 and len(s.split()) <= 5 and _NAME.fullmatch(s)
    return s if ok else None


def _clean(value: str | None, pattern: re.Pattern[str]) -> str | None:
    s = str(value or "").strip()
    return s if s and len(s) <= 80 and pattern.fullmatch(s) else None


def describe(me: Mapping[str, str | None]) -> str | None:
    """'Evan Braun, evan@example.com, id U04ABC' from whatever checks out."""
    name, email = clean_name(me.get("name")), _clean(me.get("email"), _EMAIL)
    uid = _clean(me.get("id"), _TOKEN)
    parts = [p for p in (name, email) if p]
    if uid and uid not in parts:
        parts.append(f"id {uid}" if parts else uid)
    return ", ".join(parts) or None


def add_me(text: str, found: Found) -> tuple[str, list[str]]:
    """Add a line for each label not filled in yet, plus a Name line if there's none.
    An empty `- Label:` line is filled in place; the rest go at the end of the Me section.
    Returns the new text and the labels added."""
    have = filled(text)
    new: dict[str, str] = {}
    if "name" not in have:
        names = (clean_name(me.get("name")) for me in found.values())
        name = next((n for n in names if n), None)
        if name:
            new["Name"] = name
    for label, me in found.items():
        value = describe(me)
        if value and label.lower() not in have and label.lower() not in {k.lower() for k in new}:
            new[label] = value
    if not new:
        return text, []
    added = list(new)

    lines = text.splitlines()
    for i, line in enumerate(lines):  # fill empty lines like "- Name:" where they are
        m = _LINE.match(line)
        if m and not m.group(2):
            key = next((k for k in new if k.lower() == m.group(1).strip().lower()), None)
            if key is not None:
                lines[i] = f"- {key}: {new.pop(key)}"
    rest = [f"- {k}: {v}" for k, v in new.items()]
    start = next((i for i, line in enumerate(lines) if line.strip() == ME_HEADING), None)
    if rest and start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", ME_HEADING, "", ME_NOTE, "", *rest]
    elif rest and start is not None:
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("#")), len(lines)
        )
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = rest if lines[end - 1].startswith("- ") else ["", *rest]
    return "\n".join(lines) + "\n", added


def github_me(accounts: Iterable[GhAccount]) -> dict[str, dict[str, str | None]]:
    """gh's logins, one per host, the active one first: {"GitHub": {"id": "octocat"}}."""
    out: dict[str, dict[str, str | None]] = {}
    for a in sorted(accounts, key=lambda a: not a.active):
        if a.ok and _HOST.fullmatch(a.host):
            label = "GitHub" if a.host == "github.com" else f"GitHub ({a.host})"
            out.setdefault(label, {"name": None, "id": a.login, "email": None})
    return out


def save_me(path: Path, found: Found) -> list[str]:
    """Add what's new to profile.md. Returns the labels added (none if it can't write)."""
    try:
        new, added = add_me(read(path), found)
        if added:
            path.write_text(new, encoding="utf-8")
        return added
    except OSError as exc:
        log.warning("couldn't update %s: %s", path, exc)
        return []
