from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.connectors.github import GitHubConnector
from homebase.server import create_app
from homebase.settings import load_config

from .conftest import BASE, PORT, TOKEN
from .test_github import FakeTransport

H = {"X-Homebase-Token": TOKEN}


@pytest.fixture
def gh_client(tmp_path: Path) -> Iterator[TestClient]:
    config = load_config(tmp_path)
    app = create_app(
        config,
        token=TOKEN,
        port=PORT,
        scheduler_loop=False,
        connectors=[GitHubConnector(FakeTransport())],
    )
    with TestClient(app, base_url=BASE) as c:
        yield c


def _wait_for_items(c: TestClient, n: int) -> list[dict[str, Any]]:
    for _ in range(50):
        items: list[dict[str, Any]] = c.get("/api/items").json()
        if len(items) >= n:
            return items
        asyncio.run(asyncio.sleep(0.05))
    raise AssertionError("sync never landed")


def test_github_starts_disabled_and_sync_skips(gh_client: TestClient) -> None:
    (gh,) = gh_client.get("/api/connectors").json()
    assert gh["id"] == "github" and gh["enabled"] is False
    run = gh_client.post("/api/jobs/sync:github/run", headers=H).json()
    assert run["status"] == "skipped_disabled"
    assert gh_client.get("/api/items").json() == []


def test_enable_syncs_and_fills_code_items(gh_client: TestClient) -> None:
    rows = gh_client.patch("/api/connectors/github", headers=H, json={"enabled": True}).json()
    assert rows[0]["enabled"] is True
    gh_client.post("/api/jobs/sync:github/run", headers=H)
    items = _wait_for_items(gh_client, 6)
    assert {i["kind"] for i in items} == {
        "pr_review",
        "pr_ci",
        "pr_assigned",
        "mention",
        "notification",
    }
    (gh,) = gh_client.get("/api/connectors").json()
    assert gh["health"] == "ok" and gh["last_sync_at"]


def test_ai_allowed_toggle(gh_client: TestClient) -> None:
    rows = gh_client.patch("/api/connectors/github", headers=H, json={"ai_allowed": False}).json()
    assert rows[0]["ai_allowed"] is False
    assert gh_client.get("/api/settings").json()["connectors.github.ai_allowed"] is False


def test_token_goes_to_keyring_and_is_never_returned(
    gh_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault: dict[str, str] = {}
    monkeypatch.setattr("homebase.server.set_secret", lambda k, v: vault.__setitem__(k, v))
    monkeypatch.setattr("homebase.server.get_secret", lambda k: vault.get(k))
    monkeypatch.setattr("homebase.server.delete_secret", lambda k: vault.pop(k, None))
    r = gh_client.put("/api/connectors/github/token", headers=H, json={"token": "ghp_" + "x" * 36})
    assert r.status_code == 200 and vault["github_pat"].startswith("ghp_")
    assert "ghp_" not in r.text and r.json()[0]["has_token"] is True
    assert (
        gh_client.put(
            "/api/connectors/github/token", headers=H, json={"token": "short"}
        ).status_code
        == 422
    )
    gh_client.delete("/api/connectors/github/token", headers=H)
    assert "github_pat" not in vault


def test_check_and_unknown_connector(gh_client: TestClient) -> None:
    rows = gh_client.post("/api/connectors/github/check", headers=H).json()
    assert rows[0]["health"] == "ok"
    assert gh_client.patch("/api/connectors/nope", headers=H, json={}).status_code == 404
