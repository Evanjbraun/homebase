from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from .conftest import BASE, TOKEN, WS

H = {"X-Homebase-Token": TOKEN}


def test_index_injects_token_and_csp(demo_client: TestClient) -> None:
    r = demo_client.get("/")
    assert r.status_code == 200
    assert TOKEN in r.text and "{{HOMEBASE_TOKEN}}" not in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_mutating_requires_token(demo_client: TestClient) -> None:
    assert demo_client.post("/api/sync").status_code == 401
    assert demo_client.post("/api/sync", headers={"X-Homebase-Token": "nope"}).status_code == 401
    assert demo_client.post("/api/sync", headers=H).status_code == 200


def test_foreign_origin_rejected(demo_client: TestClient) -> None:
    r = demo_client.post("/api/sync", headers={**H, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert demo_client.post("/api/sync", headers={**H, "Origin": BASE}).status_code == 200


def test_foreign_host_rejected(demo_client: TestClient) -> None:
    assert demo_client.get("/api/health", headers={"Host": "evil.example:8765"}).status_code == 403


def test_ws_requires_token(demo_client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect), demo_client.websocket_connect(f"{WS}?token=bad") as ws:
        ws.receive_json()


def test_ws_rejects_foreign_origin(demo_client: TestClient) -> None:
    with (
        pytest.raises(WebSocketDisconnect),
        demo_client.websocket_connect(
            f"{WS}?token={TOKEN}", headers={"Origin": "https://evil.example"}
        ) as ws,
    ):
        ws.receive_json()


def test_ws_accepts_good_token(demo_client: TestClient) -> None:
    with demo_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "snapshot"
