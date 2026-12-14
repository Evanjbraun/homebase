from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from homebase import store
from homebase.connectors.base import ConnectorError
from homebase.connectors.gmail import (
    API,
    CLIENT_SECRET,
    SCOPE,
    SESSION_SECRET,
    GmailAuth,
    GmailConnector,
    parse_message,
)
from homebase.connectors.mcp_generic import McpSourceConfig, to_item
from homebase.connectors.msgraph import MAIL_SCOPES, MsGraphConnector
from homebase.db import open_db
from homebase.server import create_app
from homebase.settings import load_config
from homebase.sync import sync_connector

from .conftest import BASE, PORT, TOKEN
from .test_msgraph import FakeGraph, StaticAuth

CLIENT_ID = "test.apps.googleusercontent.com"
H = {"X-Homebase-Token": TOKEN}


def message(ident: str = "m1", labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": ident,
        "threadId": "thread-1",
        "internalDate": "1796803200000",
        "labelIds": labels if labels is not None else ["INBOX", "UNREAD", "IMPORTANT"],
        "snippet": "Please review &amp; sign.",
        "payload": {
            "headers": [
                {"name": "From", "value": '"Sam" <sam@example.com>'},
                {"name": "Subject", "value": "Approval needed"},
            ]
        },
    }


class FakeGoogle:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.messages = [message()]
        self.next_page = False
        self.fail = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/token":
            fields = parse_qs(request.content.decode())
            assert fields["client_id"] == [CLIENT_ID]
            assert fields["client_secret"] == ["private-client-secret"]
            if fields["grant_type"] == ["authorization_code"]:
                assert "code_verifier" in fields
                return httpx.Response(
                    200,
                    json={
                        "access_token": "private-access",
                        "refresh_token": "private-refresh",
                        "expires_in": 3600,
                        "scope": SCOPE,
                    },
                )
            assert fields["refresh_token"] == ["private-refresh"]
            return httpx.Response(
                200, json={"access_token": "refreshed-access", "expires_in": 3600}
            )
        assert request.method == "GET"
        assert request.headers["Authorization"].startswith("Bearer ")
        if self.fail:
            return httpx.Response(self.fail, json={"error": {"message": "untrusted-private-error"}})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@example.com"})
        if path.endswith("/messages"):
            assert request.url.params["includeSpamTrash"] == "false"
            assert "in:inbox" in request.url.params["q"]
            data: dict[str, Any] = {"messages": [{"id": m["id"]} for m in self.messages]}
            if self.next_page:
                data["nextPageToken"] = "more"
            return httpx.Response(200, json=data)
        return httpx.Response(
            200, json=next(m for m in self.messages if path.endswith("/" + m["id"]))
        )


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> tuple[GmailAuth, FakeGoogle, dict[str, str]]:
    vault: dict[str, str] = {CLIENT_SECRET: "private-client-secret"}
    for module in ("homebase.connectors.gmail", "homebase.server"):
        monkeypatch.setattr(f"{module}.get_secret", lambda name: vault.get(name))
        monkeypatch.setattr(
            f"{module}.set_secret", lambda name, value: vault.__setitem__(name, value)
        )
    monkeypatch.setattr(
        "homebase.connectors.gmail.delete_secret", lambda name: vault.pop(name, None)
    )
    fake = FakeGoogle()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url=API)
    return GmailAuth(CLIENT_ID, client=client), fake, vault


def test_parse_provider_importance_and_spam_exclusion() -> None:
    item = parse_message(message(), "me@example.com")
    assert item is not None and item.author == "Sam" and item.body == "Please review & sign."
    assert item.raw["email"]["important"] and not item.raw["email"]["is_read"]
    assert "authuser=me%40example.com" in str(item.url)
    for labels in (["INBOX", "SPAM"], ["INBOX", "TRASH"], ["SENT"]):
        assert parse_message(message(labels=labels)) is None
    ordinary = parse_message(message(labels=["INBOX", "CATEGORY_PROMOTIONS"]))
    assert ordinary is not None and not ordinary.raw["email"]["important"]
    assert ordinary.raw["email"]["is_read"]


def test_oauth_state_pkce_refresh_and_sign_out(google: tuple[Any, ...]) -> None:
    auth, fake, vault = google
    url = auth.begin_login(f"{BASE}/api/connectors/gmail/callback")
    query = parse_qs(urlparse(url).query)
    assert query["scope"] == [SCOPE] and query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    with pytest.raises(ConnectorError, match="not started here"):
        asyncio.run(auth.finish_login("wrong-state", "code"))
    assert fake.requests == []
    asyncio.run(auth.finish_login(query["state"][0], "code"))
    assert auth.account_name() == "me@example.com"
    assert json.loads(vault[SESSION_SECRET])["refresh_token"] == "private-refresh"
    with pytest.raises(ConnectorError):
        asyncio.run(auth.finish_login(query["state"][0], "code"))
    assert asyncio.run(auth.token()) == "private-access"
    auth._expires = 0
    assert asyncio.run(auth.token()) == "refreshed-access"
    auth.sign_out()
    assert auth.account_name() is None and SESSION_SECRET not in vault
    with pytest.raises(ConnectorError, match="Not signed in"):
        asyncio.run(auth.token())


def test_expired_and_cancelled_sign_in(google: tuple[Any, ...]) -> None:
    auth, fake, _ = google
    query = parse_qs(urlparse(auth.begin_login(BASE)).query)
    auth._pending["started"] -= 601
    with pytest.raises(ConnectorError):
        asyncio.run(auth.finish_login(query["state"][0], "code"))
    query = parse_qs(urlparse(auth.begin_login(BASE)).query)
    with pytest.raises(ConnectorError, match="cancelled"):
        asyncio.run(auth.finish_login(query["state"][0], "", "access_denied"))
    assert fake.requests == []


def test_disconnect_during_oauth_exchange_cannot_restore_session(google: tuple[Any, ...]) -> None:
    auth, fake, vault = google
    original = fake.__call__

    def interrupted(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.url.path == "/token":
            auth.sign_out()
        return response

    auth._client = httpx.AsyncClient(transport=httpx.MockTransport(interrupted), base_url=API)
    state = parse_qs(urlparse(auth.begin_login(BASE)).query)["state"][0]
    with pytest.raises(ConnectorError, match="cancelled"):
        asyncio.run(auth.finish_login(state, "code"))
    assert SESSION_SECRET not in vault and auth._access == ""


def test_inbox_sync_and_metadata_changes(google: tuple[Any, ...], tmp_path: Path) -> None:
    auth, fake, vault = google
    vault[SESSION_SECRET] = json.dumps({"client_id": CLIENT_ID, "refresh_token": "private-refresh"})
    fake.messages += [message("spam", ["INBOX", "SPAM"]), message("normal", ["INBOX"])]
    connector = GmailConnector(auth, client=auth._client)
    conn = open_db(tmp_path / "mail.db")
    store.ensure_connector(conn, "gmail")
    result = asyncio.run(sync_connector(conn, connector))
    assert result.health.state == "ok"
    items = store.list_items(conn)
    assert len(items) == 2 and all("raw" not in item for item in items)
    first = next(item for item in items if item["external_id"] == "mail:m1")
    assert first["email"]["important"]
    old_hash = conn.execute("SELECT content_hash FROM items WHERE id=?", (first["id"],)).fetchone()[
        0
    ]
    fake.messages[0]["labelIds"] = ["INBOX"]
    changed = asyncio.run(sync_connector(conn, connector))
    assert first["id"] in changed.changed_ids
    assert store.get_item(conn, first["id"])["email"]["important"] is False
    assert (
        conn.execute("SELECT content_hash FROM items WHERE id=?", (first["id"],)).fetchone()[0]
        == old_hash
    )
    fake.messages = []
    fake.next_page = True
    asyncio.run(sync_connector(conn, connector))
    assert len(store.list_items(conn)) == 2  # incomplete pages cannot resolve existing mail
    fake.next_page = False
    asyncio.run(sync_connector(conn, connector))
    assert store.list_items(conn) == []
    conn.close()


@pytest.mark.parametrize(
    "status,state", [(401, "needs_auth"), (403, "forbidden"), (429, "rate_limited"), (503, "error")]
)
def test_honest_health_without_token_or_error_leaks(
    google: tuple[Any, ...], status: int, state: str
) -> None:
    auth, fake, vault = google
    vault[SESSION_SECRET] = json.dumps({"client_id": CLIENT_ID, "refresh_token": "private-refresh"})
    fake.fail = status
    health = asyncio.run(GmailConnector(auth, client=auth._client).health())
    assert health.state == state and "private" not in str(health.message)


def test_gmail_api_onboarding_and_secret_boundaries(
    google: tuple[Any, ...], tmp_path: Path
) -> None:
    auth, _, _ = google
    app = create_app(
        load_config(tmp_path),
        token=TOKEN,
        port=PORT,
        scheduler_loop=False,
        connectors=[GmailConnector(auth, client=auth._client)],
    )
    with TestClient(app, base_url=BASE) as client:
        assert client.post("/api/connectors/gmail/login").status_code == 401
        assert client.get("/api/connectors/gmail/callback?state=bad&code=code").status_code == 400
        login = client.post("/api/connectors/gmail/login", headers=H).json()
        state = parse_qs(urlparse(login["authorization_url"]).query)["state"][0]
        response = client.get(
            "/api/connectors/gmail/callback", params={"state": state, "code": "code"}
        )
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert (
            client.get(
                "/api/connectors/gmail/callback", params={"state": state, "code": "code"}
            ).status_code
            == 400
        )
        for path in ("/api/connectors", "/api/snapshot", "/api/settings"):
            text = client.get(path).text
            assert all(
                secret not in text
                for secret in ("private-access", "private-refresh", "private-client-secret")
            )
        assert client.get("/api/connectors").json()[0]["gmail"]["account"] == "me@example.com"
        assert (
            client.put(
                "/api/settings", headers=H, json={"email.view": "all", "email.provider": "gmail"}
            ).status_code
            == 200
        )
        assert (
            client.put("/api/settings", headers=H, json={"email.view": "invalid"}).status_code
            == 422
        )


def test_outlook_email_only_avoids_teams_and_calendar() -> None:
    fake = FakeGraph()
    connector = MsGraphConnector(
        StaticAuth(),
        email_only=True,
        focused_only=False,
        unread_only=False,
        client=httpx.AsyncClient(
            base_url="https://graph.microsoft.com/v1.0/",
            transport=httpx.MockTransport(fake.handler),
        ),
    )
    result = asyncio.run(connector.fetch(None, None))
    assert len(result.items) == 3 and result.complete_kinds == {"email"}
    assert not any("chats" in r.url.path or "calendarView" in r.url.path for r in fake.requests)
    mail_request = next(r for r in fake.requests if r.url.path.endswith("/messages"))
    assert "isRead eq false" not in mail_request.url.params["$filter"]
    assert MAIL_SCOPES == ["User.Read", "Mail.Read"]


def test_mcp_email_importance_mapping() -> None:
    cfg = McpSourceConfig(
        "mailbox",
        "mail",
        "inbox",
        kind="email",
        map={
            "external_id": "id",
            "title": "subject",
            "email_important": "important",
        },
    )
    ordinary = to_item(cfg, {"id": "1", "subject": "Newsletter", "important": "false"}, None)
    important = to_item(cfg, {"id": "2", "subject": "Review", "important": True}, None)
    assert ordinary is not None and ordinary.raw["email"]["important"] is False
    assert important is not None and important.raw["email"]["important"] is True
