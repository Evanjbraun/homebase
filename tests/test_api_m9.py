from __future__ import annotations

from fastapi.testclient import TestClient

from .conftest import TOKEN

H = {"X-Homebase-Token": TOKEN}


def _item(c: TestClient, kind: str) -> dict:  # type: ignore[type-arg]
    return next(i for i in c.get("/api/items").json() if i["kind"] == kind)


def test_no_ai_work_endpoints(demo_client: TestClient) -> None:
    """Homebase gathers, sorts, shows, and stores. Doing the work (replies, reviews) is
    for the user and their own agents, so there's nothing that drafts or answers."""
    dm = _item(demo_client, "dm")
    for path in ("draft", "ask", "prep", "ai"):
        r = demo_client.post(f"/api/items/{dm['id']}/{path}", headers=H, json={"question": "x"})
        assert r.status_code in (404, 405)


def test_card_layout_settings(demo_client: TestClient) -> None:
    r = demo_client.put(
        "/api/settings",
        headers=H,
        json={
            "cards.order": ["spend", "dms", "brief"],
            "cards.hidden": ["agents"],
            "cards.max_height_px": 300,
        },
    )
    assert r.status_code == 200
    cards = demo_client.get("/api/snapshot").json()["payload"]["cards"]
    assert cards == {"order": ["spend", "dms", "brief"], "hidden": ["agents"], "max_height_px": 300}
    for bad in (
        {"cards.order": ["nope"]},
        {"cards.hidden": ["dms", "dms"]},
        {"cards.max_height_px": 10},
    ):
        assert demo_client.put("/api/settings", headers=H, json=bad).status_code == 422
