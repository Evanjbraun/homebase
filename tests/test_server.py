from __future__ import annotations

from fastapi.testclient import TestClient

from .conftest import TOKEN

H = {"X-Homebase-Token": TOKEN}


def test_demo_populates_on_startup(demo_client: TestClient) -> None:
    snap = demo_client.get("/api/snapshot").json()
    assert snap["payload"]["demo"] is True
    assert len(snap["payload"]["items"]) >= 10
    assert snap["payload"]["connectors"][0]["health"] == "ok"


def test_empty_mode_is_honestly_empty(empty_client: TestClient) -> None:
    snap = empty_client.get("/api/snapshot").json()["payload"]
    assert snap["demo"] is False and snap["items"] == []
    # real connectors are registered but stay off until the user enables them
    assert snap["connectors"] and not any(c["enabled"] for c in snap["connectors"])


def test_items_filter(demo_client: TestClient) -> None:
    items = demo_client.get("/api/items", params={"source": "github"}).json()
    assert items and all(i["source"] == "github" for i in items)


def test_done_and_snooze(demo_client: TestClient) -> None:
    item = demo_client.get("/api/items").json()[0]
    r = demo_client.post(f"/api/items/{item['id']}/done", headers=H)
    assert r.json()["done_at"]
    assert item["id"] not in {i["id"] for i in demo_client.get("/api/items").json()}
    demo_client.post(f"/api/items/{item['id']}/undone", headers=H)
    r = demo_client.post(
        f"/api/items/{item['id']}/snooze", headers=H, json={"until": "2030-01-01T09:00:00"}
    )
    assert r.json()["snoozed_until"] == "2030-01-01T09:00:00+00:00"
    assert demo_client.post("/api/items/999999/done", headers=H).status_code == 404


def test_static_shell_served(demo_client: TestClient) -> None:
    for path in [
        "/static/app.js",
        "/static/app.css",
        "/static/design.css",
        "/static/theme-bootstrap.js",
        "/static/icons.js",
        "/static/views/home.js",
        "/static/cards/spend.js",
    ]:
        response = demo_client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path


def test_local_design_assets_are_served(demo_client: TestClient) -> None:
    for filename, content_type in [
        ("brand-mark.svg", "image/svg+xml"),
        ("icons.svg", "image/svg+xml"),
        ("LUCIDE-LICENSE.txt", "text/plain"),
    ]:
        response = demo_client.get(f"/image/{filename}")
        assert response.status_code == 200, filename
        assert response.headers["content-type"].startswith(content_type), filename
        assert response.headers["cache-control"] == "no-cache", filename
