"""High-volume AI work (collect, triage, News) defaults to Haiku at medium effort."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from homebase.brain.cheap import check_effort, default_effort, default_model
from homebase.brain.providers import claude_cli, codex_cli
from homebase.brain.providers.fake import FakeProvider
from homebase.collector import load_collector_config, register_sources
from homebase.db import open_db
from homebase.scheduler import Scheduler
from homebase.settings import RuntimeSettings, load_config

from .test_collector import CONFIG, NOW, Clock
from .test_providers import CLAUDE_HELP, FIX, _make_stub


async def _noop(_: str, __: Any) -> int:
    return 0


def _scheduler(tmp_path: Path, provider: FakeProvider, raw: dict[str, Any]) -> Scheduler:
    config = load_config(tmp_path)  # real mode: claude_cli is the default provider
    config.raw = raw
    conn = open_db(config.db_path)
    settings = RuntimeSettings(conn, config)
    settings.set("hours.timezone", "UTC")
    cfg = load_collector_config(raw)
    register_sources(conn, cfg)
    s = Scheduler(
        conn,
        config,
        settings,
        [],
        {"claude_cli": provider},
        _noop,
        profile=lambda: "",
        now=Clock(NOW),
        collector=cfg,
    )
    s.seed_jobs()
    return s


def test_defaults() -> None:
    for kind in ("collect", "triage", "news", "digest"):
        assert default_model(kind, "claude_cli") == "claude-haiku-5-5"
        assert default_effort(kind) == "medium"
    assert default_model("triage", "codex_cli") is None  # codex keeps its own default
    assert check_effort("low", "x") == "low" and check_effort("", "x") is None
    with pytest.raises(ValueError):
        check_effort("turbo", "triage")


def test_jobs_show_and_use_haiku_medium(tmp_path: Path) -> None:
    fake = FakeProvider()
    s = _scheduler(tmp_path, fake, dict(CONFIG))
    jobs = {j["id"]: j for j in s.list_jobs()}
    for job in ("triage", "collect"):
        assert jobs[job]["model"] is None  # nothing stored: the default applies at run time
        assert (jobs[job]["effective_model"], jobs[job]["effective_effort"]) == (
            "claude-haiku-5-5",
            "medium",
        )
    assert (jobs["digest"]["effective_model"], jobs["digest"]["effective_effort"]) == (
        "claude-haiku-5-5",
        "medium",
    )
    run = asyncio.run(s.run_job("collect", "manual", chain=False))
    assert run["model"] == "claude-haiku-5-5"
    req = fake.agent_requests[0]
    assert (req["model"], req["effort"]) == ("claude-haiku-5-5", "medium")


def test_config_and_jobs_page_override_the_default(tmp_path: Path) -> None:
    raw = {
        **CONFIG,
        "collector": {**CONFIG["collector"], "model": "claude-sonnet-5-5", "effort": "high"},
        "jobs": {"triage": {"effort": "low"}, "digest": {"effort": "nonsense"}},
    }
    s = _scheduler(tmp_path, FakeProvider(), raw)
    s.conn.execute("UPDATE jobs SET model = 'claude-sonnet-5-5' WHERE id = 'triage'")
    jobs = {j["id"]: j for j in s.list_jobs()}
    assert (jobs["collect"]["effective_model"], jobs["collect"]["effective_effort"]) == (
        "claude-sonnet-5-5",
        "high",
    )
    assert (jobs["triage"]["effective_model"], jobs["triage"]["effective_effort"]) == (
        "claude-sonnet-5-5",
        "low",
    )
    assert jobs["digest"]["effective_effort"] == "medium"  # bad value: warned, default kept


def test_claude_passes_effort_when_supported(tmp_path: Path) -> None:
    out = (FIX / "claude_out.json").read_text().replace("\n", "")
    help_text = CLAUDE_HELP + "  --effort <level>\n"
    p = claude_cli.ClaudeCLI(binary=_make_stub(tmp_path, help_text=help_text, out=out))
    asyncio.run(p.run("x", system="s", schema=None, model="haiku", timeout_s=30, effort="medium"))
    argv = json.loads((tmp_path / "argv.json").read_text())["argv"]
    assert argv[argv.index("--effort") + 1] == "medium"


def test_claude_skips_effort_on_older_cli(tmp_path: Path) -> None:
    out = (FIX / "claude_out.json").read_text().replace("\n", "")
    p = claude_cli.ClaudeCLI(binary=_make_stub(tmp_path, help_text=CLAUDE_HELP, out=out))
    asyncio.run(p.run("x", system="s", schema=None, model=None, timeout_s=30, effort="medium"))
    assert "--effort" not in json.loads((tmp_path / "argv.json").read_text())["argv"]


def test_codex_maps_effort_to_reasoning_effort(tmp_path: Path) -> None:
    help_text = "  --sandbox <MODE>\n  -c, --config <key=value>\n  --skip-git-repo-check\n"
    out = (FIX / "codex_out.jsonl").read_text()
    p = codex_cli.CodexCLI(binary=_make_stub(tmp_path, help_text=help_text, out=out))
    # the stub answers `exec --help` with HELP only for exactly ["--help"]; codex asks
    # `exec --help`, so give it the flags another way
    p._status = codex_cli.ProviderStatus(
        "codex_cli", True, "stub", p._binary, None, codex_cli.parse_flags(help_text)
    )
    asyncio.run(p.run("x", system="s", schema=None, model=None, timeout_s=30, effort="xhigh"))
    argv = json.loads((tmp_path / "argv.json").read_text())["argv"]
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=high"
