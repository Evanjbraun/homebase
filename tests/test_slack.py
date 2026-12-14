from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from homebase import store
from homebase.connectors.slack import (
    SlackClient,
    SlackConnector,
    clean_mrkdwn,
    first_line,
    health_for_error,
    permalink,
)
from homebase.db import open_db
from homebase.sync import sync_connector

NOW = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
T = NOW.timestamp()


def ts(minutes_ago: float) -> str:
    return f"{T - minutes_ago * 60:.6f}"


USERS = {"UME": "me", "UPRIYA": "Priya Shah", "UDANA": "Dana Ortiz", "UBOT": "HR Bot"}


class FakeSlack:
    """Minimal Slack Web API: routes by method name, records calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.errors: dict[str, dict[str, Any]] = {}
        self.status: dict[str, int] = {}
        self.updated_in_seconds = False
        self.extra_ims: list[dict[str, Any]] = []
        self.history: dict[str, list[dict[str, Any]]] = {
            "D1": [
                {
                    "type": "message",
                    "user": "UPRIYA",
                    "ts": ts(12),
                    "text": "Can you review the <https://docs.example.com/q1|Q1 draft>"
                    " before 3? cc <@UDANA>",
                },
                {"type": "message", "user": "UME", "ts": ts(10), "text": "on it"},
            ],
            "G1": [
                {
                    "type": "message",
                    "user": "UDANA",
                    "ts": ts(30),
                    "text": "lunch &amp; learn moved",
                }
            ],
            "C_ANN": [
                {
                    "type": "message",
                    "user": "UBOT",
                    "ts": ts(600),
                    "text": "<!channel> Office closed Dec 24-26",
                },
                {
                    "type": "message",
                    "subtype": "channel_join",
                    "user": "UDANA",
                    "ts": ts(700),
                    "text": "joined",
                },
            ],
        }

    def handler(self, req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        assert req.method == "POST"  # auth.test is POST-only; we POST everything
        params = dict(parse_qsl(req.content.decode()))
        self.calls.append((method, params))
        assert req.headers["Authorization"] == "Bearer xoxp-test"
        if method in self.status:
            return httpx.Response(self.status[method], headers={"Retry-After": "30"})
        if method in self.errors:
            return httpx.Response(200, json={"ok": False, **self.errors[method]})
        body = getattr(self, method.replace(".", "_"))(params)
        return httpx.Response(200, json={"ok": True, **body})

    def auth_test(self, _: Any) -> dict[str, Any]:
        return {
            "url": "https://acme.slack.com/",
            "team": "Acme",
            "user": "me",
            "team_id": "T1",
            "user_id": "UME",
        }

    def conversations_list(self, p: dict[str, str]) -> dict[str, Any]:
        if p["types"] == "im,mpim":

            def updated(cid: str) -> int:  # last activity = newest message
                newest = max(float(m["ts"]) for m in self.history[cid])
                return int(newest) if self.updated_in_seconds else int(newest * 1000)

            return {
                "channels": [
                    # Per the docs: 1:1 IM objects have no `updated`; MPIMs do (ms).
                    {"id": "D1", "is_im": True, "user": "UPRIYA", "created": 1498500348},
                    {"id": "G1", "is_mpim": True, "updated": updated("G1")},
                    *self.extra_ims,
                ],
                "response_metadata": {"next_cursor": ""},
            }
        if not p.get("cursor"):
            return {
                "channels": [{"id": "C_GEN", "name": "general"}],
                "response_metadata": {"next_cursor": "page2"},
            }
        return {
            "channels": [{"id": "C_ANN", "name": "announcements"}],
            "response_metadata": {"next_cursor": ""},
        }

    def conversations_history(self, p: dict[str, str]) -> dict[str, Any]:
        msgs = [
            m for m in self.history.get(p["channel"], []) if float(m["ts"]) > float(p["oldest"])
        ]
        return {"messages": sorted(msgs, key=lambda m: -float(m["ts"])), "has_more": False}

    def users_info(self, p: dict[str, str]) -> dict[str, Any]:
        return {"user": {"id": p["user"], "profile": {"display_name": USERS.get(p["user"], "")}}}

    def search_messages(self, p: dict[str, str]) -> dict[str, Any]:
        assert p["query"].startswith("<@UME> after:")
        return {
            "messages": {
                "matches": [
                    {
                        "ts": ts(40),
                        "user": "UDANA",
                        "text": "<@UME> can you confirm the rollout date?",
                        "channel": {"id": "C_LAUNCH", "name": "launch"},
                        "permalink": "https://acme.slack.com/archives/C_LAUNCH/p1",
                    },
                    # the same message we already have from the DM: must not duplicate
                    {
                        "ts": self.history["D1"][0]["ts"],
                        "user": "UPRIYA",
                        "text": "dup",
                        "channel": {"id": "D1"},
                        "permalink": "https://acme.slack.com/x",
                    },
                ]
            }
        }


def connector(fake: FakeSlack, channels: list[str] | None = None) -> SlackConnector:
    http = httpx.AsyncClient(
        base_url="https://slack.com/api/",
        transport=httpx.MockTransport(fake.handler),
        headers={"Authorization": "Bearer xoxp-test"},
    )
    return SlackConnector(
        SlackClient("xoxp-test", http),
        announcement_channels=["#announcements"] if channels is None else channels,
        now=lambda: NOW,
    )


def kinds(result: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for i in result.items:
        out.setdefault(i.kind, []).append(i)
    return out


def test_fetch_dms_mentions_announcements() -> None:
    fake = FakeSlack()
    k = kinds(asyncio.run(connector(fake).fetch(None, None)))
    dm_titles = sorted(i.title for i in k["dm"])
    assert dm_titles == [
        "Can you review the Q1 draft before 3? cc @Dana Ortiz",
        "lunch & learn moved",
    ]  # my own "on it" is skipped
    priya = next(i for i in k["dm"] if i.author == "Priya Shah")
    assert priya.url == f"https://acme.slack.com/archives/D1/p{priya.raw['ts'].replace('.', '')}"
    assert priya.thread_id == f"D1:{priya.raw['ts']}"
    (ann,) = k["announcement"]  # channel_join skipped; channel resolved across pages
    assert ann.title == "#announcements: @channel Office closed Dec 24-26"
    (mention,) = k["mention"]  # the DM duplicate is dropped
    assert mention.author == "Dana Ortiz" and mention.url.endswith("/p1")


def test_incremental_cursor_skips_unchanged_conversations() -> None:
    fake = FakeSlack()
    c = connector(fake)
    first = asyncio.run(c.fetch(None, None))
    fake.calls.clear()
    second = asyncio.run(c.fetch(None, first.cursor))
    histories = {p["channel"]: p for m, p in fake.calls if m == "conversations.history"}
    assert "G1" not in histories  # MPIM `updated` is older than what we've seen: no call
    assert float(histories["D1"]["oldest"]) > T - 15 * 60  # IM re-checked only from last seen
    assert not [i for i in second.items if i.kind == "dm"]  # nothing duplicated

    fake.history["D1"].append({"type": "message", "user": "UPRIYA", "ts": ts(1), "text": "ping"})
    third = asyncio.run(c.fetch(None, second.cursor))
    assert [i.title for i in third.items if i.kind == "dm"] == ["ping"]


def test_updated_in_seconds_also_works() -> None:
    fake = FakeSlack()
    fake.updated_in_seconds = True
    result = asyncio.run(connector(fake).fetch(None, None))
    assert any(i.kind == "dm" for i in result.items)


def test_sync_records_health_and_items(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    store.ensure_connector(conn, "slack")
    c = connector(FakeSlack())
    assert asyncio.run(c.health()).message == "Acme as me"
    out = asyncio.run(sync_connector(conn, c))
    assert out.health.state == "ok" and len(out.changed_ids) == 4
    cursor = conn.execute("SELECT cursor FROM connectors WHERE id='slack'").fetchone()[0]
    assert "D1" in json.loads(cursor)["seen"]


@pytest.mark.parametrize(
    "error,state",
    [
        ("invalid_auth", "needs_auth"),
        ("token_revoked", "needs_auth"),
        ("missing_scope", "forbidden"),
        ("ratelimited", "rate_limited"),
        ("team_access_not_granted", "needs_admin_consent"),
        ("fatal_error", "error"),
    ],
)
def test_error_mapping(error: str, state: str) -> None:
    assert health_for_error(error, {"needed": "im:history"}).state == state


def test_missing_scope_and_429_surface_honestly(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    fake = FakeSlack()
    fake.errors["search.messages"] = {"error": "missing_scope", "needed": "search:read"}
    out = asyncio.run(sync_connector(conn, connector(fake)))
    assert out.health.state == "forbidden" and "search:read" in (out.health.message or "")

    fake2 = FakeSlack()
    fake2.status["conversations.list"] = 429
    out2 = asyncio.run(sync_connector(conn, connector(fake2)))
    assert out2.health.state == "rate_limited" and "30" in (out2.health.message or "")


def test_no_token_needs_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("homebase.connectors.slack.get_secret", lambda _: None)
    h = asyncio.run(SlackConnector().health())
    assert h.state == "needs_auth" and "slack-setup" in (h.message or "")


def test_clean_mrkdwn() -> None:
    names = {"U1": "Priya"}
    assert (
        clean_mrkdwn("hi <@U1> and <@U2|bob> in <#C1|eng> <!here> <!subteam^S1|@oncall>", names)
        == "hi @Priya and @bob in #eng @here @oncall"
    )
    assert (
        clean_mrkdwn("see <https://x.io/a|the doc> or <https://y.io> &lt;3", {})
        == "see the doc or https://y.io <3"
    )
    assert first_line("a" * 200).endswith("…") and len(first_line("a" * 200)) == 140
    assert (
        permalink("https://acme.slack.com/", "C1", "1700000000.123456")
        == "https://acme.slack.com/archives/C1/p1700000000123456"
    )


def test_dm_rotation_covers_every_conversation_within_budget() -> None:
    from homebase.connectors import slack as slack_mod

    fake = FakeSlack()
    fake.extra_ims = [{"id": f"DX{i:03d}", "is_im": True, "user": "UDANA"} for i in range(60)]
    c = connector(fake, channels=[])
    checked: set[str] = set()
    cursor = None
    for _ in range(3):
        fake.calls.clear()
        r = asyncio.run(c.fetch(None, cursor))
        cursor = r.cursor
        calls = [p["channel"] for m, p in fake.calls if m == "conversations.history"]
        assert len(calls) <= slack_mod.MAX_CONVERSATIONS
        checked |= set(calls)
    assert {f"DX{i:03d}" for i in range(60)} <= checked  # nobody is starved
