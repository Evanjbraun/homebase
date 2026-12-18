from __future__ import annotations

from fastapi.testclient import TestClient

from .conftest import TOKEN

H = {"X-Homebase-Token": TOKEN}


def test_demo_home_has_brief_tasks_and_triaged_items(demo_client: TestClient) -> None:
    snap = demo_client.get("/api/snapshot").json()["payload"]
    assert snap["digest"]["bullets"]
    assert any(t["status"] == "suggested" for t in snap["tasks"])
    assert all(i["priority"] for i in snap["items"])  # demo warmup triaged everything
    statuses = {r["job_id"]: r["status"] for r in snap["runs"]}
    assert statuses["triage"] == "ok" and statuses["digest"] == "ok"


def test_task_lifecycle(demo_client: TestClient) -> None:
    task = next(t for t in demo_client.get("/api/tasks").json() if t["status"] == "suggested")
    r = demo_client.post(f"/api/tasks/{task['id']}/accept", headers=H)
    assert r.json()["status"] == "open"
    assert demo_client.post(f"/api/tasks/{task['id']}/accept", headers=H).status_code == 409
    assert demo_client.post(f"/api/tasks/{task['id']}/done", headers=H).json()["status"] == "done"
    assert demo_client.post("/api/tasks/99999/done", headers=H).status_code == 404
    assert demo_client.post(f"/api/tasks/{task['id']}/explode", headers=H).status_code == 409


def test_create_tasks(demo_client: TestClient) -> None:
    r = demo_client.post("/api/tasks", headers=H, json={"title": "Write RFC", "due": "2026-12-12"})
    assert r.json()["origin"] == "user" and r.json()["due"] == "2026-12-12"
    item = demo_client.get("/api/items").json()[0]
    t = demo_client.post(f"/api/items/{item['id']}/task", headers=H).json()
    assert t["item_id"] == item["id"] and t["status"] == "open"
    assert demo_client.post("/api/tasks", headers=H, json={"title": ""}).status_code == 422


def test_settings_put_is_atomic_and_validated(demo_client: TestClient) -> None:
    r = demo_client.put(
        "/api/settings", headers=H, json={"ai.max_runs_per_hour": 3, "ai.max_runs_per_day": "lots"}
    )
    assert r.status_code == 422
    assert demo_client.get("/api/settings").json()["ai.max_runs_per_hour"] == 12  # rolled back
    r = demo_client.put("/api/settings", headers=H, json={"ai.default_provider": "gpt-9000"})
    assert r.status_code == 422
    assert demo_client.put("/api/settings", headers=H, json={"x": 1}).status_code == 422
    for bad in ("22:00-24:00", "08:00-18:60"):  # the right shape, but not a time of day
        r = demo_client.put("/api/settings", headers=H, json={"hours.quiet": bad})
        assert r.status_code == 422, bad


def test_kill_switch_via_api_blocks_run_now(demo_client: TestClient) -> None:
    demo_client.put("/api/settings", headers=H, json={"ai.kill_switch": True})
    run = demo_client.post("/api/jobs/digest/run", headers=H).json()
    assert run["status"] == "skipped_kill_switch"
    demo_client.put("/api/settings", headers=H, json={"ai.kill_switch": False})
    assert demo_client.post("/api/jobs/digest/run", headers=H).json()["status"] == "ok"


def test_job_patch(demo_client: TestClient) -> None:
    r = demo_client.patch("/api/jobs/triage", headers=H, json={"provider": "codex_cli"})
    assert r.json()["provider"] == "codex_cli"
    r = demo_client.patch("/api/jobs/triage", headers=H, json={"provider": ""})
    assert r.json()["provider"] is None
    assert (
        demo_client.patch("/api/jobs/triage", headers=H, json={"provider": "nope"}).status_code
        == 422
    )
    r = demo_client.patch("/api/jobs/digest", headers=H, json={"enabled": False})
    assert r.json()["enabled"] is False
    assert demo_client.post("/api/jobs/missing/run", headers=H).status_code == 404


def test_providers_endpoint(demo_client: TestClient) -> None:
    ids = {p["id"] for p in demo_client.get("/api/providers").json()}
    assert ids == {"fake", "claude_cli", "codex_cli"}
