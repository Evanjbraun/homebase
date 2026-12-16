"""Setup page, Claude connector toggles, collector sources (SQLite), Test now, honest scan,
MCP import, config reload, the login service, and the agent brief. Account checks and
~/.claude.json are stubbed (see conftest): no real CLIs, no real config files."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.accounts import AiAccount, GhAccount
from homebase.agent_brief import claude_import_line
from homebase.brain.providers.base import AgentRun, ProviderResult, Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.collector import upsert_server
from homebase.mcp_config import FoundServer
from homebase.server import create_app
from homebase.settings import load_config

from .conftest import BASE, PORT, TOKEN

H = {"X-Homebase-Token": TOKEN}
SECRET = "ghp_" + "c" * 36
SLACK = "mcp__claude_ai_Slack__slack_search_messages"
TOML = '# mine, by hand\n[collector]\nprovider = "fake"\n'


class Scanner(FakeProvider):
    id = "claude_cli"

    async def run_agent(self, prompt: str, **kw: Any) -> Any:  # type: ignore[override]
        if kw.get("schema", {}).get("required") == ["tools"]:  # the scan's discovery call
            usage = Usage(
                input_tokens=100, output_tokens=20, cost_usd=0.001, cost_source="reported"
            )
            return AgentRun(
                ProviderResult("", {"tools": [SLACK]}, usage, "claude-haiku-5-5"),
                available_tools=[],
                mcp_servers={"claude_ai_Slack": "pending", "claude_ai_Jira": "needs-auth"},
            )
        return await super().run_agent(prompt, **kw)


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> list[FoundServer]:
    async def claude() -> AiAccount:
        return AiAccount("claude_cli", True, True, "claude.ai (pro) as me@x.dev", True)

    async def codex() -> AiAccount:
        return AiAccount("codex_cli", False, None, "`codex` not found on PATH")

    async def gh() -> tuple[list[GhAccount], str | None]:
        return [GhAccount("ghe.corp.com", "me", True, True)], None

    found = [
        FoundServer(
            "user:github", "github", "Claude Code (user)", "~/.claude.json",
            {"command": "npx", "env": {"GITHUB_TOKEN": SECRET}},
        )
    ]  # fmt: skip
    monkeypatch.setattr("homebase.accounts.claude_account", claude)
    monkeypatch.setattr("homebase.accounts.codex_account", codex)
    monkeypatch.setattr("homebase.accounts.gh_accounts", gh)
    monkeypatch.setattr("homebase.mcp_config.find_servers", lambda: found)
    return found


def _client(tmp_path: Path, *, demo: bool = False, toml: str = "") -> TestClient:
    if toml:
        (tmp_path / "config.toml").write_text(toml, encoding="utf-8")
    config = load_config(tmp_path, demo=demo)
    providers = {"fake": FakeProvider(), "claude_cli": Scanner()}
    app = create_app(config, token=TOKEN, port=PORT, scheduler_loop=False, providers=providers)
    return TestClient(app, base_url=BASE)


@pytest.fixture
def client(tmp_path: Path, stubs: list[FoundServer]) -> Iterator[TestClient]:
    with _client(tmp_path, toml=TOML) as c:
        yield c


def _conn(client: TestClient) -> Any:
    return client.app.state.conn  # type: ignore[attr-defined]


SOURCE = {"servers": ["claude_ai_Slack"], "kinds": ["dm", "mention"], "look_for": "DMs to me"}


def test_setup_status_never_shows_secrets(client: TestClient) -> None:
    snap = client.get("/api/snapshot").json()["payload"]
    assert snap["setup"]["needed"] is True and snap["run_mode"] == "terminal"
    s = client.get("/api/setup").json()
    assert s["python"]["ok"] and s["ai"]["claude"]["summary"] == "claude.ai (pro) as me@x.dev"
    assert s["import"][0]["secrets"] == ["env.GITHUB_TOKEN"]
    assert SECRET not in json.dumps(s)


def test_claude_connector_toggles_persist_in_sqlite(client: TestClient, tmp_path: Path) -> None:
    upsert_server(_conn(client), "claude_ai_Slack", status="connected", tools=[SLACK])
    view = client.get("/api/collector").json()
    (sv,) = view["servers"]
    assert sv["label"] == "Slack" and sv["counts"]["read"] == 1 and sv["on"] is False
    assert view["enabled"] is True  # the collector is on by default
    assert view["hidden"][0]["name"] == "github"  # isolation hides it: said, not silent
    r = client.put("/api/collector/servers/claude_ai_Slack", json={"on": True}, headers=H)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["servers"][0]["on"] is True and view["servers"][0]["source"] == "slack"
    (src,) = view["sources"]
    assert src["origin"] == "ui" and "dm" in src["kinds"]  # suggested from the name
    assert (tmp_path / "config.toml").read_text() == TOML  # the UI never edits config.toml
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == "collect")
    assert job["enabled"] and job["schedule"] == {"every_minutes": 30}
    off = client.put("/api/collector/servers/claude_ai_Slack", json={"on": False}, headers=H)
    assert off.json()["servers"][0]["on"] is False and off.json()["sources"]  # paused, kept
    missing = client.put("/api/collector/servers/nope", json={"on": True}, headers=H)
    assert missing.status_code == 404
    assert client.get("/api/snapshot").json()["payload"]["setup"]["needed"] is False


def test_add_edit_delete_a_source(client: TestClient, tmp_path: Path) -> None:
    r = client.put("/api/collector/sources/slack", json=SOURCE, headers=H)
    assert r.status_code == 200, r.text
    assert [s["name"] for s in r.json()["sources"]] == ["slack"]
    assert "agent:slack" in [c["id"] for c in client.get("/api/connectors").json()]
    edited = {**SOURCE, "look_for": "Only DMs"}
    view = client.put("/api/collector/sources/slack", json=edited, headers=H).json()
    assert view["sources"][0]["look_for"] == "Only DMs"
    bad = client.put(
        "/api/collector/sources/w",
        json={"tools": ["mcp__s__schedule_message"], "look_for": "x"},
        headers=H,
    )
    assert bad.status_code == 422 and "schedule" in bad.text
    assert client.delete("/api/collector/sources/slack", headers=H).json()["sources"] == []
    assert client.delete("/api/collector/sources/slack", headers=H).status_code == 404
    assert (tmp_path / "config.toml").read_text() == TOML


def test_sources_by_hand_in_config_toml_are_read_only_here(
    client: TestClient, tmp_path: Path
) -> None:
    hand = TOML + '[[collector.sources]]\nname = "mine"\nservers = ["x"]\nlook_for = "x"\n'
    (tmp_path / "config.toml").write_text(hand, encoding="utf-8")
    client.post("/api/config/reload", headers=H)
    (src,) = client.get("/api/collector").json()["sources"]
    assert src["origin"] == "config"
    r = client.put("/api/collector/sources/mine", json=SOURCE, headers=H)
    assert r.status_code == 409 and "config.toml" in r.text


def test_test_now_runs_one_source(client: TestClient) -> None:
    upsert_server(_conn(client), "claude_ai_Slack", status="connected", tools=[SLACK])
    client.put("/api/collector/sources/slack", json=SOURCE, headers=H)
    client.put("/api/collector/sources/mail", json={**SOURCE, "kinds": ["email"]}, headers=H)
    r = client.post("/api/collector/sources/slack/test", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run"]["status"] == "ok" and body["source"]["id"] == "agent:slack"
    assert body["source"]["health"] == "ok" and body["items_stored"] == 0
    other = next(c for c in client.get("/api/connectors").json() if c["id"] == "agent:mail")
    assert other["last_sync_at"] is None  # only the tested source ran


def test_bad_config_is_shown_and_the_running_config_kept(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "config.toml"
    good = TOML + '[[collector.sources]]\nname = "mine"\nservers = ["x"]\nlook_for = "a"\n'
    path.write_text(good, encoding="utf-8")
    client.post("/api/config/reload", headers=H)
    path.write_text(good + "\n[broken\n", encoding="utf-8")
    state = client.post("/api/config/reload", headers=H).json()
    assert "wasn't applied" in state["config_error"]
    assert [s["name"] for s in client.get("/api/collector").json()["sources"]] == ["mine"]
    path.write_text(good.replace('look_for = "a"', 'look_for = "Edited by hand"'))
    assert client.post("/api/config/reload", headers=H).json()["config_error"] is None
    assert client.get("/api/collector").json()["sources"][0]["look_for"] == "Edited by hand"


def test_github_host_applies_live(client: TestClient, tmp_path: Path) -> None:
    r = client.put("/api/connectors/github/host", json={"host": "https://GHE.corp.com/"}, headers=H)
    assert r.status_code == 200, r.text
    gh = next(c for c in client.get("/api/connectors").json() if c["id"] == "github")
    assert gh["github"] == {"host": "ghe.corp.com"}
    assert "ghe.corp.com" not in (tmp_path / "config.toml").read_text()  # saved in SQLite
    bad = client.put("/api/connectors/github/host", json={"host": "a b"}, headers=H)
    assert bad.status_code == 422


def test_import_writes_references_not_secrets(client: TestClient, tmp_path: Path) -> None:
    upsert_server(_conn(client), "claude_ai_Slack", status="connected", tools=[SLACK])
    r = client.post("/api/setup/import", json={"ids": ["user:github"], "mode": "env"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["servers"][0]["needs_env"] == ["GITHUB_TOKEN"]
    text = (tmp_path / "mcp.json").read_text()
    assert SECRET not in text and "${GITHUB_TOKEN}" in text
    stale = _conn(client).execute("SELECT stale FROM mcp_servers").fetchone()[0]
    assert stale == 1  # the next run looks at the tools again
    assert client.post("/api/setup/import", json={"ids": ["nope"]}, headers=H).status_code == 404


def test_scan_reports_keeps_servers_and_records_usage(client: TestClient) -> None:
    client.put("/api/settings", json={"ai.kill_switch": True}, headers=H)
    assert client.post("/api/collector/scan", headers=H).status_code == 409  # AI off
    client.put("/api/settings", json={"ai.kill_switch": False}, headers=H)
    r = client.post("/api/collector/scan", headers=H)
    assert r.status_code == 200, r.text
    report = r.json()
    by = {s["name"]: s for s in report["servers"]}
    assert by["claude_ai_Slack"]["status"] == "connected"  # connected after the first event
    assert by["claude_ai_Jira"]["status"] == "needs-auth"
    assert report["exit_code"] == 0  # not signed in to Jira: the user's choice, not a failure
    assert report["hidden"][0]["name"] == "github"
    servers = {s["name"]: s for s in client.get("/api/collector").json()["servers"]}
    assert servers["claude_ai_Slack"]["counts"]["read"] == 1  # kept for the Connectors page
    assert "connect it in claude.ai" in servers["claude_ai_Jira"]["note"]
    row = (
        _conn(client)
        .execute("SELECT provider, model FROM usage_events WHERE feature = 'scan'")
        .fetchone()
    )
    assert tuple(row) == ("claude_cli", "claude-haiku-5-5")  # the scan's cost is on the record


def test_login_service(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    status = client.get("/api/service").json()
    assert status["run_mode"] == "terminal" and status["installed"] is False
    calls: list[Any] = []

    def install(port: int, data_dir: Path, **kw: Any) -> tuple[bool, list[str]]:
        calls.append((port, kw))
        return True, ["ran schtasks /Create"]

    monkeypatch.setattr("homebase.service.install", install)
    r = client.post("/api/service/install", headers=H).json()
    assert r["installed"] and r["takes_over_when_terminal_closes"] and calls[0][0] == PORT


def test_agent_brief_is_short_living_and_linkable(client: TestClient, tmp_path: Path) -> None:
    client.put("/api/connectors/github/host", json={"host": "ghe.corp.com"}, headers=H)
    b = client.post("/api/brief/refresh", headers=H).json()
    assert b["words"] <= 500 and "## How to help" in b["text"] and "ghe.corp.com" in b["text"]
    assert Path(b["path"]) == tmp_path / "agents.md"
    b = client.put("/api/brief/notes", json={"notes": "- Focus: the Q1 launch"}, headers=H).json()
    assert "- Focus: the Q1 launch" in b["text"] and b["notes"] == "- Focus: the Q1 launch"
    long = " ".join(["word"] * 201)
    assert client.put("/api/brief/notes", json={"notes": long}, headers=H).status_code == 422
    # Edited by hand in the file: the edit is kept, not overwritten.
    path = tmp_path / "agents.md"
    path.write_text(path.read_text().replace("the Q1 launch", "hiring"), encoding="utf-8")
    b = client.post("/api/brief/refresh", headers=H).json()
    assert "- Focus: hiring" in b["text"] and b["notes"] == "- Focus: hiring"
    # Opt in to Claude Code and Codex memory, then out again.
    b = client.put("/api/brief/links", json={"claude": True, "codex": True}, headers=H).json()
    assert b["links"] == {"claude": True, "codex": True}
    line = claude_import_line(Path(b["path"]))
    assert line in Path(b["memory_files"]["claude"]).read_text()  # @<path>: the live file
    assert "Focus: hiring" in Path(b["memory_files"]["codex"]).read_text()
    b = client.put("/api/brief/links", json={"claude": False, "codex": False}, headers=H).json()
    assert b["links"] == {"claude": False, "codex": False}
    assert line not in Path(b["memory_files"]["claude"]).read_text()


def test_demo_saves_nothing(tmp_path: Path, stubs: list[FoundServer]) -> None:
    with _client(tmp_path, demo=True) as c:
        r = c.put("/api/collector/sources/slack", json=SOURCE, headers=H)
        assert r.status_code == 422 and c.get("/api/collector").json()["sources"] == []
        assert c.get("/api/snapshot").json()["payload"]["setup"]["needed"] is False


def test_setup_done_dismisses_and_adds_the_gh_login_to_the_profile(
    client: TestClient, tmp_path: Path
) -> None:
    assert client.post("/api/setup/done", headers=H).json()["needed"] is False
    assert "- GitHub (ghe.corp.com): me\n" in (tmp_path / "profile.md").read_text("utf-8")


def test_sync_now_also_reads_claude_connectors(client: TestClient) -> None:
    assert client.post("/api/sync", headers=H).json()["collecting"] is False  # none on yet
    upsert_server(_conn(client), "claude_ai_Slack", status="connected", tools=[SLACK])
    client.put("/api/collector/sources/slack", json=SOURCE, headers=H)
    assert client.post("/api/sync", headers=H).json()["collecting"] is True


def test_setup_offers_the_github_host_gh_knows(client: TestClient) -> None:
    g = client.get("/api/setup", headers=H).json()["github"]
    assert g["accounts"] == [{"host": "ghe.corp.com", "login": "me", "active": True, "ok": True}]
    assert g["host"] is None and g["suggested"] == "ghe.corp.com" and g["enabled"] is False


def test_turning_github_on_takes_the_host_from_gh(client: TestClient) -> None:
    r = client.patch("/api/connectors/github", headers=H, json={"enabled": True})
    assert r.status_code == 200
    settings = client.app.state.settings  # type: ignore[attr-defined]
    assert settings.get("connectors.github.host") == "ghe.corp.com"
    g = client.get("/api/setup", headers=H).json()["github"]
    assert g["host"] == "ghe.corp.com" and g["enabled"] is True


def test_connector_view_marks_suggested_and_thin_reads(client: TestClient) -> None:
    conn = _conn(client)
    upsert_server(
        conn, "claude_ai_Slack", status="connected", tools=["mcp__claude_ai_Slack__search"]
    )
    upsert_server(conn, "claude_ai_Figma", status="connected", tools=["mcp__claude_ai_Figma__get"])
    view = client.get("/api/collector", headers=H).json()
    assert {s["name"]: s["suggested"] for s in view["servers"]} == {
        "claude_ai_Figma": False,
        "claude_ai_Slack": True,
    }
    client.put("/api/collector/servers/claude_ai_Slack", headers=H, json={"on": True})
    conn.execute("UPDATE connectors SET first_found = 0, last_found = 0 WHERE id = 'agent:slack'")
    (src,) = [
        s for s in client.get("/api/collector", headers=H).json()["sources"] if s["name"] == "slack"
    ]
    assert src["first_found"] == 0 and src["thin"] is True
    live = {c["id"]: c for c in client.get("/api/connectors", headers=H).json()}
    assert live["agent:slack"]["thin"] is True  # the Home banner reads it from here
