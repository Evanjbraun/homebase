from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from .conftest import TOKEN, WS

H = {"X-Homebase-Token": TOKEN}


def _until(ws: WebSocketTestSession, type_: str, seen: list[dict[str, Any]]) -> dict[str, Any]:
    while True:
        msg = ws.receive_json()
        seen.append(msg)
        if msg["type"] == type_:
            return msg


def test_snapshot_then_gapless_sequenced_events(demo_client: TestClient) -> None:
    with demo_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        snap = ws.receive_json()
        assert snap["type"] == "snapshot"
        payload = snap["payload"]
        assert payload["digest"] and payload["tasks"] and payload["jobs"]
        item_id = payload["items"][0]["id"]

        seen: list[dict[str, Any]] = []
        demo_client.post(f"/api/items/{item_id}/done", headers=H)
        ev = _until(ws, "items.upserted", seen)
        assert ev["payload"][0]["done_at"]

        demo_client.post("/api/sync", headers=H)
        _until(ws, "connectors.updated", seen)
        seqs = [m["seq"] for m in seen]
        assert seqs == list(range(snap["seq"] + 1, snap["seq"] + 1 + len(seqs)))


def test_snapshot_request_returns_current_seq(demo_client: TestClient) -> None:
    with demo_client.websocket_connect(f"{WS}?token={TOKEN}") as ws:
        ws.receive_json()
        seen: list[dict[str, Any]] = []
        demo_client.post("/api/sync", headers=H)
        _until(ws, "connectors.updated", seen)
        ws.send_json({"type": "snapshot.request"})
        again = _until(ws, "snapshot", seen)
        assert again["seq"] == seen[-2]["seq"]  # reflects exactly the last event sent
