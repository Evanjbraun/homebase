"""Setup: Python check, account detection, presets, saving choices in SQLite (config.toml
untouched), and the terminal wizard driven by scripted answers. Fixtures only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from homebase import accounts, setup, store
from homebase.accounts import AiAccount, GhAccount
from homebase.collector import effective_config
from homebase.db import open_db
from homebase.mcp_config import FoundServer
from homebase.scan import ScanReport, ServerReport
from homebase.settings import Config, RuntimeSettings, load_config
from homebase.setup_wizard import Wizard, report_lines, run_wizard


def test_python_report() -> None:
    uv = setup.python_report("C:/Users/me/AppData/Roaming/uv/tools/homebase/Scripts/python.exe")
    assert uv["install_method"] == "uv tool" and uv["upgrade"] == "uv tool upgrade homebase"
    old = setup.python_report("/usr/bin/python3", (3, 9, 6))
    assert not old["ok"] and old["required"] == "3.11"
    assert (
        setup.python_report("/home/me/.local/pipx/venvs/homebase/bin/python")["install_method"]
        == "pipx"
    )


def test_suggestions_and_unique_names() -> None:
    cal = setup.suggest_source("claude_ai_Google_Calendar", set())
    assert cal["name"] == "google_calendar" and cal["window"] == "upcoming"
    assert cal["kinds"] == ["meeting"]
    slack = setup.suggest_source("claude_ai_Slack", {"slack"})
    assert slack["name"] == "slack-2" and "dm" in slack["kinds"]
    odd = setup.suggest_source("__Weird Server!!", set())
    assert odd["name"] == "weird-server" and odd["kinds"] == setup.DEFAULT_PRESET["kinds"]


def test_claude_summary() -> None:
    sub = accounts.summarize_claude(
        {"loggedIn": True, "authMethod": "claude.ai", "email": "me@x.dev", "orgName": "Acme",
         "subscriptionType": "max", "apiProvider": "firstParty"}
    )  # fmt: skip
    assert sub.summary == "claude.ai (max) as me@x.dev, organization Acme" and sub.connectors
    api = accounts.summarize_claude(
        {"loggedIn": True, "authMethod": "apiKey", "apiProvider": "firstParty"}
    )
    assert api.summary.startswith("Anthropic API") and api.connectors is False
    cloud = accounts.summarize_claude({"loggedIn": True, "apiProvider": "bedrock"})
    assert "bedrock" in cloud.summary and cloud.connectors is False
    assert accounts.summarize_claude({"loggedIn": False}).logged_in is False


def test_gh_hosts_every_account_on_every_host() -> None:
    data = {
        "hosts": {
            "github.com": [
                {"state": "success", "active": True, "host": "github.com", "login": "me"},
                {"state": "success", "active": False, "host": "github.com", "login": "work"},
            ],
            "ghe.corp.com": [
                {"state": "error", "active": True, "host": "ghe.corp.com", "login": "me2"}
            ],
        }
    }
    got = accounts.parse_gh_hosts(data)
    assert [(a.host, a.login, a.ok) for a in got] == [
        ("github.com", "me", True),
        ("github.com", "work", True),
        ("ghe.corp.com", "me2", False),
    ]
    only_ghe = [GhAccount("ghe.corp.com", "me", True, True)]
    assert accounts.default_gh_host(only_ghe) == "ghe.corp.com"  # auto-filled
    assert accounts.default_gh_host(got) == "github.com"
    assert accounts.default_gh_host(got, "ghe.corp.com") == "ghe.corp.com"


def _db(tmp_path: Path) -> tuple[Config, Any, RuntimeSettings]:
    config = load_config(tmp_path)
    conn = open_db(config.db_path)
    return config, conn, RuntimeSettings(conn, config)


MAIL = {"name": "mail", "servers": ["claude_ai_Gmail"], "kinds": ["email"], "look_for": "mail"}


def test_apply_saves_in_sqlite_and_leaves_config_toml_alone(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("# mine, by hand\n", encoding="utf-8")
    config, conn, settings = _db(tmp_path)
    github = {"host": "https://GHE.corp.com/", "enabled": True}
    saved = setup.apply(conn, settings, config.raw, sources=[MAIL], github=github)
    assert [s.name for s in saved] == ["mail"]
    assert (tmp_path / "config.toml").read_text() == "# mine, by hand\n"
    cfg = effective_config(config.raw, conn)
    assert cfg.enabled and [(s.name, s.origin) for s in cfg.sources] == [("mail", "ui")]
    assert store.connector_enabled(conn, "agent:mail") and store.connector_enabled(conn, "github")
    assert settings.get("connectors.github.host") == "ghe.corp.com"
    # A fresh process (Homebase restarting) sees the same setup: it lasts past setup.
    conn2 = open_db(config.db_path)
    assert [s.name for s in effective_config(config.raw, conn2).sources] == ["mail"]


def test_apply_is_all_or_nothing(tmp_path: Path) -> None:
    config, conn, settings = _db(tmp_path)
    write = {"name": "w", "tools": ["mcp__s__send_message"], "look_for": "x"}
    with pytest.raises(ValueError, match="send"):
        setup.apply(conn, settings, config.raw, sources=[MAIL, write])
    assert effective_config(config.raw, conn).sources == []  # mail wasn't kept either
    with pytest.raises(ValueError):
        setup.apply(conn, settings, config.raw, github={"host": "not a host/with spaces"})
    raw = {"collector": {"sources": [{"name": "mail", "servers": ["x"], "look_for": "x"}]}}
    with pytest.raises(ValueError, match="config.toml"):
        setup.apply(conn, settings, raw, sources=[MAIL])


def test_config_toml_wins_a_name_clash(tmp_path: Path) -> None:
    config, conn, settings = _db(tmp_path)
    setup.apply(conn, settings, config.raw, sources=[MAIL])
    raw = {"collector": {"sources": [{"name": "mail", "servers": ["x"], "look_for": "by hand"}]}}
    cfg = effective_config(raw, conn)
    assert [(s.name, s.origin) for s in cfg.sources] == [("mail", "config")]
    assert "agent:mail-dup" in dict(cfg.broken)
    assert not effective_config({"collector": {"enabled": False}}, conn).enabled
    assert effective_config({"collector": {"enabled": False}}, conn, enabled=True).enabled


# ---------------------------------------------------------------- the terminal wizard


def _report() -> ScanReport:
    return ScanReport(
        servers=[
            ServerReport("claude_ai_Slack", "connected", "claude.ai connector",
                         ["mcp__claude_ai_Slack__slack_search_messages"]),
            ServerReport("claude_ai_Jira", "needs-auth", "claude.ai connector", [],
                         "Jira isn't signed in."),
        ]
    )  # fmt: skip


def _wizard(tmp_path: Path, answers: list[str], **kw: Any) -> tuple[int, list[str], Any]:
    out: list[str] = []
    replies = iter(answers)
    config, conn, _ = _db(tmp_path)

    async def claude() -> AiAccount:
        return AiAccount("claude_cli", True, True, "claude.ai (max) as me@x.dev", True)

    async def codex() -> AiAccount:
        return AiAccount("codex_cli", False, None, "`codex` not found on PATH")

    async def gh() -> tuple[list[GhAccount], str | None]:
        return [GhAccount("ghe.corp.com", "me", True, True)], None

    async def scan() -> ScanReport:
        return _report()

    code = run_wizard(
        config,
        conn,
        port=8765,
        ask=lambda _: next(replies),
        out=out.append,
        claude=claude,
        codex=codex,
        gh=gh,
        found=kw.get("found", lambda: []),
        scan=scan,
        install_service=kw.get("install_service"),
        service_installed=lambda: False,
    )
    return code, out, conn


def test_wizard_saves_chosen_connectors_and_github_host(tmp_path: Path) -> None:
    answers = [
        "",  # GitHub host: take the auto-filled one
        "y",  # turn the GitHub connector on (it's optional: default no)
        "",  # run the scan
        "",  # turn on every connector with read tools
        "",  # keep the suggested look_for
        "",  # save it
    ]
    code, out, conn = _wizard(tmp_path, answers)
    assert code == 0
    settings = RuntimeSettings(conn, load_config(tmp_path))
    assert settings.get("connectors.github.host") == "ghe.corp.com"
    assert store.connector_enabled(conn, "github")
    (src,) = effective_config({}, conn).sources
    assert src.name == "slack" and src.servers == ("claude_ai_Slack",)
    assert store.connector_enabled(conn, "agent:slack")
    assert not (tmp_path / "config.toml").exists()  # config.toml is yours alone
    text = "\n".join(out)
    assert "content they read goes to claude.ai (max) as me@x.dev" in text
    assert "1 not signed in (not counted)" in text  # counted, but not as a failure
    brief = (tmp_path / "agents.md").read_text(encoding="utf-8")
    assert "ghe.corp.com" in brief and "Slack" in brief  # the agent brief knows the setup


def test_wizard_declined_saves_nothing(tmp_path: Path) -> None:
    code, _, conn = _wizard(tmp_path, ["", "", "n", "n"])
    assert code == 0 and effective_config({}, conn).sources == []
    assert RuntimeSettings(conn, load_config(tmp_path)).get("connectors.github.host") is None


def test_wizard_offers_the_login_service(tmp_path: Path) -> None:
    calls: list[str] = []

    def install() -> tuple[bool, list[str]]:
        calls.append("install")
        return True, ["installed"]

    answers = ["", "", "n", "n", ""]  # ..., then Enter: yes, install the login service
    code, out, _ = _wizard(tmp_path, answers, install_service=install)
    assert code == 0 and calls == ["install"]
    assert any("stops when the terminal closes" in line for line in out)


def test_wizard_imports_with_env_references(tmp_path: Path) -> None:
    secret = "ghp_" + "b" * 36
    found = FoundServer(
        "user:github", "github", "Claude Code (user)", "~/.claude.json",
        {"command": "npx", "env": {"GITHUB_TOKEN": secret}},
    )  # fmt: skip
    answers = [
        "", "",  # GitHub host + off
        "1", "e",  # import server 1, secrets as environment variables
        "", "",  # run the scan, import first
        "none",  # no sources
        "",  # save it
    ]  # fmt: skip
    code, out, _ = _wizard(tmp_path, answers, found=lambda: [found])
    assert code == 0
    text = (tmp_path / "mcp.json").read_text()
    assert secret not in text and "${GITHUB_TOKEN}" in text
    assert any("set GITHUB_TOKEN in Homebase's environment" in line for line in out)


def test_report_lines_mention_hidden_servers() -> None:
    report = _report()
    report.hidden = [FoundServer("user:pg", "postgres", "Claude Desktop", "x", {})]
    text = "\n".join(report_lines(report))
    assert "postgres" in text and "Hidden:" in text


# ---------------------------------------------------------------- suggestions and switches


def test_only_message_connectors_are_suggested() -> None:
    for name in ("claude_ai_Slack", "claude_ai_Gmail", "claude_ai_Google_Calendar",
                 "claude_ai_Atlassian", "claude_ai_PagerDuty", "teams"):  # fmt: skip
        assert setup.is_suggested(name), name
    for name in ("claude_ai_Figma", "claude_ai_Canva", "claude_ai_Notion", "my_files"):
        assert not setup.is_suggested(name), name
    pd = setup.suggest_source("claude_ai_PagerDuty", set())
    assert pd["kinds"] == ["ticket"] and "Incidents" in pd["look_for"]


def test_find_server_by_name_label_or_unique_part() -> None:
    names = ["claude_ai_Slack", "claude_ai_Google_Calendar", "claude_ai_Google_Drive", "my_files"]
    assert setup.find_server(names, "slack") == "claude_ai_Slack"
    assert setup.find_server(names, "Google Calendar") == "claude_ai_Google_Calendar"
    assert setup.find_server(names, "drive") == "claude_ai_Google_Drive"
    assert setup.find_server(names, "my-files") == "my_files"
    assert setup.find_server(names, "google") is None  # two match: say which
    assert setup.find_server(names, "  ") is None


def test_switch_server_makes_then_reuses_its_source(tmp_path: Path) -> None:
    config, conn, settings = _db(tmp_path)
    settings.set("collector.enabled", False)
    assert setup.switch_server(conn, settings, config.raw, "claude_ai_Slack", False) is None
    assert setup.switch_server(conn, settings, config.raw, "claude_ai_Slack", True) == "slack"
    assert store.connector_enabled(conn, "agent:slack") and settings.get("collector.enabled")
    assert setup.switch_server(conn, settings, config.raw, "claude_ai_Slack", False) == "slack"
    assert not store.connector_enabled(conn, "agent:slack")
    assert setup.switch_server(conn, settings, config.raw, "claude_ai_Slack", True) == "slack"
    assert [s.name for s in effective_config({}, conn).sources] == ["slack"]  # no duplicate


def test_wizard_picks_only_message_connectors_by_default(tmp_path: Path) -> None:
    config, conn, settings = _db(tmp_path)
    report = ScanReport(
        servers=[
            ServerReport("claude_ai_Figma", "connected", "claude.ai connector",
                         ["mcp__claude_ai_Figma__get_file"]),
            ServerReport("claude_ai_Slack", "connected", "claude.ai connector",
                         ["mcp__claude_ai_Slack__slack_search_messages"]),
        ]
    )  # fmt: skip
    asked: list[str] = []
    out: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return ""  # Enter: the default

    chosen = Wizard(config, conn, settings, ask, out.append).connectors(report)
    assert [c["servers"] for c in chosen] == [["claude_ai_Slack"]]
    assert "[1]" in asked[0]  # Slack is listed first and picked; Figma isn't
    assert any("Slack" in line and "(suggested)" in line for line in out)
    assert any("Figma" in line and "(suggested)" not in line for line in out)
