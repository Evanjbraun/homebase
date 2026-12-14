"""agents.md: under 500 words always, your notes kept, and nothing from a source whose
"Send content to AI" is off. Fixtures only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from homebase import agent_brief
from homebase.db import open_db
from homebase.settings import RuntimeSettings, load_config

NOW = datetime.now(UTC)


def _iso(delta: timedelta = timedelta(0)) -> str:
    return (NOW - delta).isoformat(timespec="seconds")


def _env(tmp_path: Path) -> tuple[object, object, RuntimeSettings]:
    config = load_config(tmp_path)
    conn = open_db(config.db_path)
    return config, conn, RuntimeSettings(conn, config)


def _busy(conn: object, n: int = 60) -> None:
    c = conn  # type: ignore[assignment]
    for i in range(n):
        c.execute(  # type: ignore[attr-defined]
            "INSERT INTO tasks (title, status, origin, created_at, updated_at)"
            " VALUES (?, 'open', 'user', ?, ?)",
            (f"Task number {i} with a long descriptive title about the work", _iso(), _iso()),
        )
        c.execute(  # type: ignore[attr-defined]
            "INSERT INTO agent_sessions (id, provider, tier, cwd, started_at)"
            " VALUES (?, 'claude_code', 'detected', ?, ?)",
            (f"s{i}", f"/code/project-{i % 9}", _iso(timedelta(days=1))),
        )
        for source in ("slack", "secret-src"):
            c.execute(  # type: ignore[attr-defined]
                "INSERT INTO items (source, kind, external_id, author, title, received_at,"
                " content_hash, created_at, updated_at) VALUES (?, 'dm', ?, ?, ?, ?, 'h', ?, ?)",
                (
                    source,
                    f"{source}-{i}",
                    f"{source} person {i % 7}",
                    f"{source} message {i} SSN 123-45-6789",
                    _iso(timedelta(hours=1)),
                    _iso(),
                    _iso(),
                ),
            )
            item_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]  # type: ignore[attr-defined]
            c.execute(  # type: ignore[attr-defined]
                "INSERT INTO annotations (item_id, item_hash, priority, created_at)"
                " VALUES (?, 'h', 'p0', ?)",
                (item_id, _iso()),
            )


def test_always_under_500_words_and_keeps_how_to_help(tmp_path: Path) -> None:
    config, conn, settings = _env(tmp_path)
    (tmp_path / "profile.md").write_text(
        "- Role: Staff engineer\n- VIPs: Dana Ortiz\n- Current projects: billing rewrite\n"
    )
    _busy(conn)
    brief = agent_brief.refresh(conn, config, settings)  # type: ignore[arg-type]
    assert brief.words <= agent_brief.MAX_WORDS
    text = brief.text
    assert "## How to help" in text and "Ask before anything that sends" in text
    assert "Role: Staff engineer" in text or "## What they pay attention to" not in text
    assert agent_brief.notes_in(text) == ""  # placeholder means no notes yet


def test_ai_off_sources_and_redaction(tmp_path: Path) -> None:
    config, conn, settings = _env(tmp_path)
    settings.set("connectors.secret-src.ai_allowed", False)
    _busy(conn, 3)
    text = agent_brief.refresh(conn, config, settings).text  # type: ignore[arg-type]
    assert "secret-src message" not in text and "secret-src person" not in text
    assert "123-45-6789" not in text  # default redaction pattern applies


def test_notes_over_the_limit_are_refused_and_the_file_kept(tmp_path: Path) -> None:
    config, conn, settings = _env(tmp_path)
    brief = agent_brief.save_notes(conn, config, settings, "- Keep PRs small")  # type: ignore[arg-type]
    assert "- Keep PRs small" in brief.text
    with pytest.raises(agent_brief.BriefError, match="under 200"):
        agent_brief.save_notes(conn, config, settings, " ".join(["w"] * 201))  # type: ignore[arg-type]
    path = tmp_path / "agents.md"
    path.write_text(path.read_text().replace("- Keep PRs small", " ".join(["w"] * 300)))
    with pytest.raises(agent_brief.BriefError):
        agent_brief.refresh(conn, config, settings)  # type: ignore[arg-type]
    assert " ".join(["w"] * 300) in path.read_text()  # your text is never cut or lost


def test_signed_out_connectors_are_listed_only_when_homebase_reads_them(tmp_path: Path) -> None:
    from homebase.collector import save_source, upsert_server
    from homebase.store import set_connector_enabled

    config, conn, settings = _env(tmp_path)
    c = conn  # type: ignore[assignment]
    for name, status in (("claude_ai_Gmail", "needs-auth"), ("claude_ai_Jira", "needs-auth"),
                         ("local", "failed"), ("claude_ai_Slack", "connected")):  # fmt: skip
        upsert_server(c, name, status=status)
    save_source(c, {"name": "jira", "servers": ["claude_ai_Jira"], "look_for": "tickets"})
    set_connector_enabled(c, "agent:jira", True)
    text = agent_brief.refresh(c, config, settings).text  # type: ignore[arg-type]
    assert "Jira (needs-auth)" in text and "local (failed)" in text
    assert "Gmail" not in text  # never signed in, and nothing reads it


def test_unchanged_content_is_not_rewritten(tmp_path: Path) -> None:
    config, conn, settings = _env(tmp_path)
    first = agent_brief.refresh(conn, config, settings)  # type: ignore[arg-type]
    later = NOW + timedelta(days=3)
    again = agent_brief.refresh(conn, config, settings, now=later)  # type: ignore[arg-type]
    assert first.changed and not again.changed and again.text == first.text
