from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homebase.connectors.msgraph import MsalAuth, MsGraphConnector
from homebase.server import create_app
from homebase.settings import load_config

from .conftest import BASE, PORT, TOKEN
from .test_msgraph import GUID, FakeMsalApp

H = {"X-Homebase-Token": TOKEN}


@pytest.fixture
def ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, MsalAuth]]:
    # No network (MSAL authority discovery) and no real keyring writes in tests.
    vault: dict[str, str] = {}
    monkeypatch.setattr("homebase.connectors.msgraph.get_secret", lambda k: vault.get(k))
    monkeypatch.setattr(
        "homebase.connectors.msgraph.set_secret", lambda k, v: vault.__setitem__(k, v)
    )
    monkeypatch.setattr("msal.PublicClientApplication", lambda *a, **k: FakeMsalApp({}))
    auth = MsalAuth("", "", tmp_path / "c.bin")
    app = create_app(
        load_config(tmp_path),
        token=TOKEN,
        port=PORT,
        scheduler_loop=False,
        connectors=[MsGraphConnector(auth)],
    )
    with TestClient(app, base_url=BASE) as c:
        yield c, auth


def test_needs_client_id_first(ms: tuple[TestClient, MsalAuth]) -> None:
    c, _ = ms
    (row,) = c.post("/api/connectors/msgraph/check", headers=H).json()
    assert row["health"] == "needs_auth" and "client ID" in row["health_msg"]
    assert c.post("/api/connectors/msgraph/login", headers=H).status_code == 422


def test_set_app_validates_guid_and_persists(ms: tuple[TestClient, MsalAuth]) -> None:
    c, auth = ms
    assert (
        c.put(
            "/api/connectors/msgraph/app", headers=H, json={"client_id": "not-a-guid"}
        ).status_code
        == 422
    )
    (row,) = c.put(
        "/api/connectors/msgraph/app",
        headers=H,
        json={"client_id": GUID, "tenant": "contoso.onmicrosoft.com"},
    ).json()
    assert row["graph"]["client_id"] == GUID and auth.tenant == "contoso.onmicrosoft.com"
    assert c.get("/api/settings").json()  # settings still serialize


def test_device_login_flow(ms: tuple[TestClient, MsalAuth], tmp_path: Path) -> None:
    c, auth = ms
    c.put("/api/connectors/msgraph/app", headers=H, json={"client_id": GUID})
    auth._app = FakeMsalApp(
        {"access_token": "t", "id_token_claims": {"preferred_username": "me@acme.com"}}
    )

    class NoopStore:
        def save(self) -> None: ...

        def clear(self) -> None: ...

    auth._store = NoopStore()  # type: ignore[assignment]
    login = c.post("/api/connectors/msgraph/login", headers=H).json()
    assert login["user_code"] == "ABCD-EFGH" and login["verification_uri"]
    for _ in range(40):
        status = c.get("/api/connectors/msgraph/login").json()
        if status["status"] == "done":
            break
        asyncio.run(asyncio.sleep(0.05))
    assert status == {**status, "status": "done", "account": "me@acme.com"}
    (row,) = c.post("/api/connectors/msgraph/logout", headers=H).json()
    assert row["graph"]["login"]["status"] == "idle"
