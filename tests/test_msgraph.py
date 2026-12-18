from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from homebase import store
from homebase.connectors.base import ConnectorError
from homebase.connectors.msgraph import (
    EncryptedFileCache,
    MsalAuth,
    MsGraphConnector,
    _dt,
    health_for_graph,
    health_for_msal,
    html_to_text,
)
from homebase.db import open_db
from homebase.sync import sync_connector

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
GUID = "11111111-2222-3333-4444-555555555555"


def iso(delta_min: float) -> str:
    return (NOW + timedelta(minutes=delta_min)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


class StaticAuth:
    def __init__(self) -> None:
        self.calls = 0

    async def token(self) -> str:
        self.calls += 1
        return "access-token"


class FakeGraph:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.fail: dict[str, httpx.Response] = {}
        self.mail = [
            {
                "id": "m1",
                "subject": "Contract renewal: action needed",
                "bodyPreview": "Redlines.",
                "from": {"emailAddress": {"name": "Jordan Patel", "address": "jordan@acme.com"}},
                "receivedDateTime": iso(-300),
                "webLink": "https://outlook.office.com/m1",
                "conversationId": "c1",
                "inferenceClassification": "focused",
            },
            {
                "id": "m2",
                "subject": "Weekly newsletter",
                "bodyPreview": "",
                "from": {"emailAddress": {"name": "News", "address": "news@vendor.com"}},
                "receivedDateTime": iso(-200),
                "webLink": "https://outlook.office.com/m2",
                "inferenceClassification": "other",
            },
            {
                "id": "m3",
                "subject": "Q4 all-hands recording",
                "bodyPreview": "Slides inside.",
                "from": {"emailAddress": {"name": "All Company", "address": "AllCompany@acme.com"}},
                "receivedDateTime": iso(-1000),
                "webLink": "https://outlook.office.com/m3",
                "inferenceClassification": "other",
            },
        ]
        self.chats = [
            {
                "id": "chat1",
                "chatType": "oneOnOne",
                "topic": None,
                "webUrl": "https://teams.microsoft.com/l/chat/chat1",
                "lastMessagePreview": {
                    "id": "msg9",
                    "createdDateTime": iso(-180),
                    "isDeleted": False,
                    "body": {
                        "contentType": "html",
                        "content": "<p>Budget sheet is updated &amp; needs sign-off</p>",
                    },
                    "from": {"user": {"id": "u-alex", "displayName": "Alex Kim"}},
                },
            },
            {
                "id": "chat2",
                "chatType": "group",
                "topic": "Launch",
                "webUrl": "https://teams.microsoft.com/l/chat/chat2",
                "lastMessagePreview": {
                    "id": "msg3",
                    "createdDateTime": iso(-20),
                    "isDeleted": False,
                    "body": {"content": "on it"},
                    "from": {"user": {"id": "u-me", "displayName": "Me"}},
                },
            },
            {
                "id": "chat3",
                "chatType": "oneOnOne",
                "lastMessagePreview": {
                    "id": "old",
                    "createdDateTime": iso(-60 * 24 * 10),
                    "body": {"content": "ancient"},
                    "from": {"user": {"id": "u-x", "displayName": "X"}},
                },
            },
        ]
        self.events = [
            {
                "id": "e1",
                "subject": "Q1 roadmap sync",
                "isCancelled": False,
                "start": {"dateTime": iso(45).rstrip("Z"), "timeZone": "UTC"},
                "end": {"dateTime": iso(75).rstrip("Z"), "timeZone": "UTC"},
                "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/e1"},
                "organizer": {"emailAddress": {"name": "Priya Shah"}},
                "location": {"displayName": ""},
                "webLink": "https://outlook.office.com/e1",
            },
            {
                "id": "e2",
                "subject": "Cancelled thing",
                "isCancelled": True,
                "start": {"dateTime": iso(90).rstrip("Z")},
                "end": {"dateTime": iso(120).rstrip("Z")},
            },
        ]

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path.removeprefix("/v1.0/")
        assert req.headers["Authorization"] == "Bearer access-token"
        if path in self.fail:
            return self.fail[path]
        if path == "me":
            return httpx.Response(200, json={"id": "u-me", "mail": "me@acme.com"})
        if path == "me/mailFolders/inbox/messages":
            return httpx.Response(200, json={"value": self.mail})
        if path == "me/chats":
            return httpx.Response(200, json={"value": self.chats})
        if path == "me/calendarView":
            return httpx.Response(200, json={"value": self.events})
        return httpx.Response(404, json={"error": {"code": "NotFound", "message": path}})


def connector(fake: FakeGraph, **kw: Any) -> MsGraphConnector:
    client = httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0/", transport=httpx.MockTransport(fake.handler)
    )
    return MsGraphConnector(
        StaticAuth(),
        client=client,
        now=lambda: NOW,
        announcement_senders=["allcompany@acme.com"],
        **kw,
    )


def by_kind(items: list[Any]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for i in items:
        out.setdefault(i.kind, []).append(i)
    return out


def test_a_cut_off_mail_page_never_resolves_mail() -> None:
    fake = FakeGraph()
    serve = fake.handler

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/messages"):  # more mail than one page holds
            more = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skip=50"
            serve(req)
            return httpx.Response(200, json={"value": fake.mail, "@odata.nextLink": more})
        return serve(req)

    fake.handler = handler  # type: ignore[method-assign]
    result = asyncio.run(connector(fake).fetch(None, None))
    assert result.complete_kinds == {"meeting"}  # unread mail it didn't fetch stays put


def test_fetch_mail_chats_calendar() -> None:
    fake = FakeGraph()
    result = asyncio.run(connector(fake).fetch(None, None))
    k = by_kind(result.items)
    (email,) = k["email"]  # "other" (unfocused) newsletter skipped
    assert email.source == "outlook" and email.author == "Jordan Patel"
    assert email.url == "https://outlook.office.com/m1" and email.thread_id == "mail:c1"
    (ann,) = k["announcement"]  # announcement senders bypass the Focused filter
    assert ann.title == "Q4 all-hands recording"
    (chat,) = k["chat"]  # my own last message and a 10-day-old chat are skipped
    assert chat.source == "teams" and chat.title == "Budget sheet is updated & needs sign-off"
    (meeting,) = k["meeting"]  # cancelled event skipped
    assert meeting.url.endswith("/meetup-join/e1")
    assert meeting.received_at == NOW + timedelta(minutes=45)
    assert result.complete_kinds == {"email", "meeting"}

    mail_req = next(r for r in fake.requests if r.url.path.endswith("/messages"))
    flt = mail_req.url.params["$filter"]
    assert flt.startswith("receivedDateTime ge") and "isRead eq false" in flt
    assert mail_req.url.params["$orderby"] == "receivedDateTime desc"


def test_focused_only_off_includes_other() -> None:
    result = asyncio.run(connector(FakeGraph(), focused_only=False).fetch(None, None))
    assert len(by_kind(result.items)["email"]) == 2


def test_read_mail_resolves_across_sources(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    store.ensure_connector(conn, "msgraph")
    fake = FakeGraph()
    c = connector(fake)
    asyncio.run(sync_connector(conn, c))
    assert {i["source"] for i in store.list_items(conn)} == {"outlook", "teams"}
    fake.mail = [m for m in fake.mail if m["id"] != "m1"]  # read in Outlook
    asyncio.run(sync_connector(conn, c))
    ids = {i["external_id"] for i in store.list_items(conn)}
    assert "mail:m1" not in ids and "chat:chat1:msg9" in ids  # chats aren't a complete set


@pytest.mark.parametrize(
    "status,body,state",
    [
        (
            401,
            {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}},
            "needs_auth",
        ),
        (
            403,
            {
                "error": {
                    "code": "Authorization_RequestDenied",
                    "message": "Insufficient privileges",
                }
            },
            "needs_admin_consent",
        ),
        (
            403,
            {"error": {"code": "Other", "message": "Admin consent required for Chat.Read"}},
            "needs_admin_consent",
        ),
        (403, {"error": {"code": "Other", "message": "nope"}}, "forbidden"),
        (429, {"error": {"code": "TooManyRequests", "message": "slow"}}, "rate_limited"),
        (503, "unavailable", "error"),
    ],
)
def test_graph_error_mapping(status: int, body: Any, state: str) -> None:
    h = health_for_graph(status, body)
    assert h.state == state
    if isinstance(body, dict):
        assert body["error"]["message"] in (h.message or "")  # exact Graph error is shown


def test_consent_error_during_sync_is_honest(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    fake = FakeGraph()
    fake.fail["me/chats"] = httpx.Response(
        403,
        json={
            "error": {
                "code": "Authorization_RequestDenied",
                "message": "Chat.Read needs admin approval",
            }
        },
    )
    out = asyncio.run(sync_connector(conn, connector(fake)))
    assert out.health.state == "needs_admin_consent"
    assert "Chat.Read needs admin approval" in (out.health.message or "")


def test_429_includes_retry_after() -> None:
    fake = FakeGraph()
    fake.fail["me"] = httpx.Response(
        429,
        headers={"Retry-After": "12"},
        json={"error": {"code": "TooManyRequests", "message": "x"}},
    )
    h = asyncio.run(connector(fake).health())
    assert h.state == "rate_limited" and "12s" in (h.message or "")


def test_msal_error_mapping() -> None:
    consent = health_for_msal(
        {
            "error": "invalid_grant",
            "error_description": "AADSTS65001: The user or administrator has not consented",
        }
    )
    assert consent.state == "needs_admin_consent" and "AADSTS65001" in (consent.message or "")
    assert health_for_msal({"error": "expired_token"}).state == "needs_auth"


def test_helpers() -> None:
    assert html_to_text("<div>a<br>b &amp; <b>c</b></div>") == "a\nb & c"
    assert _dt("2026-12-07T15:00:00.1234567Z") == datetime(
        2026, 12, 7, 15, 0, 0, 123456, tzinfo=UTC
    )
    assert _dt("2026-12-07T15:00:00") == datetime(2026, 12, 7, 15, tzinfo=UTC)


# ---------- auth: encrypted cache + device flow ----------


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    v: dict[str, str] = {}
    monkeypatch.setattr("homebase.connectors.msgraph.get_secret", lambda k: v.get(k))
    monkeypatch.setattr(
        "homebase.connectors.msgraph.set_secret", lambda k, val: v.__setitem__(k, val)
    )
    return v


def test_encrypted_cache_roundtrip_and_key_loss(tmp_path: Path, vault: dict[str, str]) -> None:
    path = tmp_path / "cache.bin"
    c = EncryptedFileCache(path)
    c.cache.deserialize('{"AccessToken": {"k": {"secret": "TOPSECRET"}}}')
    c.cache.has_state_changed = True
    c.save()
    assert path.exists() and b"TOPSECRET" not in path.read_bytes()  # encrypted at rest
    assert len(vault["msgraph_cache_key"]) == 44  # only the small key is in the keyring
    assert "TOPSECRET" in EncryptedFileCache(path).cache.serialize()
    vault.clear()  # key lost -> cache can't be read -> discarded, user signs in again
    assert "TOPSECRET" not in EncryptedFileCache(path).cache.serialize()
    assert not path.exists()


def test_auth_without_client_id_needs_setup(tmp_path: Path) -> None:
    with pytest.raises(ConnectorError) as ei:
        asyncio.run(MsalAuth("", "", tmp_path / "c.bin").token())
    assert ei.value.health.state == "needs_auth" and "client ID" in (ei.value.health.message or "")


class FakeMsalApp:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.accounts: list[dict[str, Any]] = []

    def initiate_device_flow(self, scopes: list[str]) -> dict[str, Any]:
        assert "offline_access" not in scopes  # MSAL rejects reserved scopes
        return {
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://microsoft.com/devicelogin",
            "expires_in": 900,
            "message": "To sign in, use a web browser...",
        }

    def acquire_token_by_device_flow(self, flow: dict[str, Any]) -> dict[str, Any]:
        if "access_token" in self.result:
            self.accounts = [{"username": "me@acme.com"}]
        return self.result

    def get_accounts(self) -> list[dict[str, Any]]:
        return self.accounts

    def acquire_token_silent(self, scopes: list[str], account: Any) -> dict[str, Any]:
        return {"access_token": "silent-token"}


def _auth_with(tmp_path: Path, result: dict[str, Any]) -> MsalAuth:
    auth = MsalAuth(GUID, "", tmp_path / "c.bin")
    auth._app = FakeMsalApp(result)

    class NoopStore:
        def save(self) -> None: ...

        def clear(self) -> None: ...

    auth._store = NoopStore()  # type: ignore[assignment]
    return auth


def test_device_login_success_then_silent_token(tmp_path: Path) -> None:
    auth = _auth_with(
        tmp_path, {"access_token": "t", "id_token_claims": {"preferred_username": "me@acme.com"}}
    )
    done: list[bool] = []

    async def on_done() -> None:
        done.append(True)

    async def go() -> None:
        login = await auth.start_device_login(on_done)
        assert login.status == "pending" and login.user_code == "ABCD-EFGH"
        assert login.task is not None
        await login.task

    asyncio.run(go())
    assert done and auth.login.status == "done" and auth.login.account == "me@acme.com"
    assert asyncio.run(auth.token()) == "silent-token"
    assert auth.account_name() == "me@acme.com"


def test_device_login_consent_failure(tmp_path: Path) -> None:
    auth = _auth_with(
        tmp_path,
        {"error": "invalid_grant", "error_description": "AADSTS90094: Admin consent is required"},
    )

    async def go() -> None:
        login = await auth.start_device_login(lambda: asyncio.sleep(0))
        assert login.task is not None
        await login.task

    asyncio.run(go())
    assert auth.login.status == "error" and "AADSTS90094" in (auth.login.message or "")


def test_chats_fall_back_when_graph_rejects_orderby() -> None:
    fake = FakeGraph()
    orig = fake.handler

    chat_calls: list[httpx.Request] = []

    def picky(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/me/chats"):
            chat_calls.append(req)
        if req.url.path.endswith("/me/chats") and "$orderby" in req.url.params:
            return httpx.Response(
                400, json={"error": {"code": "BadRequest", "message": "Query option not supported"}}
            )
        return orig(req)

    fake.handler = picky  # type: ignore[method-assign]
    result = asyncio.run(connector(fake).fetch(None, None))
    assert [i.external_id for i in result.items if i.kind == "chat"] == ["chat:chat1:msg9"]
    assert len(chat_calls) == 2 and "$orderby" not in chat_calls[1].url.params


def test_system_and_bot_messages_are_skipped() -> None:
    fake = FakeGraph()
    fake.chats = [
        {
            "id": "s",
            "lastMessagePreview": {
                "id": "1",
                "createdDateTime": iso(-5),
                "messageType": "systemEventMessage",
                "from": None,
                "body": {"content": "<systemEventMessage/>"},
            },
        },
        {
            "id": "b",
            "lastMessagePreview": {
                "id": "2",
                "createdDateTime": iso(-5),
                "messageType": "message",
                "body": {"content": "hi"},
                "from": {"user": None, "application": {"id": "bot"}},
            },
        },
    ]
    result = asyncio.run(connector(fake).fetch(None, None))
    assert not [i for i in result.items if i.kind == "chat"]
