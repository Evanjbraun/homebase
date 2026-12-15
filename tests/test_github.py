from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from homebase import store
from homebase.connectors.base import ConnectorError, ConnectorHealth
from homebase.connectors.github import (
    GhCliTransport,
    GitHubConnector,
    HttpTransport,
    api_to_html_url,
    health_for_status,
    parse_graphql,
    parse_notifications,
)
from homebase.db import open_db
from homebase.sync import sync_connector

FIX = Path(__file__).parent / "fixtures"


def graphql_fixture() -> dict[str, Any]:
    return json.loads((FIX / "github_graphql.json").read_text())


def notif_fixture() -> list[dict[str, Any]]:
    return json.loads((FIX / "github_notifications.json").read_text())


class FakeTransport:
    name = "fake"

    def __init__(
        self,
        data: dict[str, Any] | None = None,
        notifs: Any = None,
        health: ConnectorHealth | None = None,
        error: ConnectorError | None = None,
    ):
        self.data = data if data is not None else graphql_fixture()
        self.notifs = notifs if notifs is not None else notif_fixture()
        self._health = health or ConnectorHealth("ok", "fake")
        self.error = error
        self.variables: dict[str, Any] = {}

    async def check(self) -> ConnectorHealth:
        return self._health

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if self.error:
            raise self.error
        self.variables = variables
        return self.data

    async def rest(self, path: str) -> Any:
        assert path.startswith("notifications")
        return self.notifs


def by_kind(items: list[Any]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for i in items:
        out.setdefault(i.kind, []).append(i)
    return out


def test_parse_graphql_kinds_and_dedupe() -> None:
    k = by_kind(parse_graphql(graphql_fixture()))
    (review,) = k["pr_review"]
    assert review.title == "Review requested: acme/api#482 Add rate limiter"
    assert review.author == "octo-dev" and review.thread_id == "gh:acme/api#482"
    (ci,) = k["pr_ci"]  # green PR and PR without checks are not items
    assert ci.external_id == "ci:acme/web#1290:bbb222"  # a new failing push is a new item
    assert ci.body == "2 of 4 checks failed: ci/lint, e2e-chrome."
    assert ci.url == "https://github.com/acme/web/pull/1290/checks"
    (assigned,) = k["pr_assigned"]  # #482 already shown as a review request
    assert assigned.external_id == "assigned:acme/infra#55"
    (mention,) = k["mention"]  # the #482 mention is deduped too
    assert mention.author == "sam-r" and mention.url.endswith("/issues/77")


def test_parse_notifications_dedupes_and_links() -> None:
    items = parse_notifications(notif_fixture(), {"https://github.com/acme/api/pull/482"})
    assert [i.external_id for i in items] == ["notif:9001", "notif:9003"]
    assert items[0].url == "https://github.com/acme/payments/issues/12"
    assert items[0].title == "Comment: Flaky test in payments"
    assert items[1].url == "https://github.com/acme/sdk"  # release -> repo fallback


def test_api_to_html_url() -> None:
    assert (
        api_to_html_url("https://api.github.com/repos/o/r/pulls/3", None)
        == "https://github.com/o/r/pull/3"
    )
    assert (
        api_to_html_url("https://evil.example/x", "https://github.com/o/r")
        == "https://github.com/o/r"
    )
    assert api_to_html_url(None, None) is None


def test_fetch_queries_and_complete_kinds() -> None:
    t = FakeTransport()
    result = asyncio.run(GitHubConnector(t).fetch(None, None))
    assert "review-requested:@me" in t.variables["rr"]
    assert result.complete_kinds == {
        "pr_review",
        "pr_changes",
        "pr_ci",
        "pr_assigned",
        "mention",
        "notification",
    }
    assert len(result.items) == 6


def test_sync_resolves_items_that_disappear_and_revives_them(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    store.ensure_connector(conn, "github")
    t = FakeTransport()
    c = GitHubConnector(t)
    asyncio.run(sync_connector(conn, c))
    assert len(store.list_items(conn)) == 6

    gone = graphql_fixture()
    gone["data"]["reviewRequests"]["nodes"] = []  # review was submitted / request removed
    t.data, t.notifs = gone, []
    out = asyncio.run(sync_connector(conn, c))
    visible = {i["external_id"] for i in store.list_items(conn)}
    assert "review:acme/api#482" not in visible and "notif:9001" not in visible
    assert "assigned:acme/api#482" in visible  # now surfaces as assigned instead
    assert out.changed_ids  # the UI is told so the rows disappear live

    t.data, t.notifs = graphql_fixture(), notif_fixture()
    asyncio.run(sync_connector(conn, c))
    assert "review:acme/api#482" in {i["external_id"] for i in store.list_items(conn)}


def test_user_done_survives_resync(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    store.ensure_connector(conn, "github")
    c = GitHubConnector(FakeTransport())
    asyncio.run(sync_connector(conn, c))
    item = next(i for i in store.list_items(conn) if i["kind"] == "pr_ci")
    store.set_item_state(conn, item["id"], done_at="2026-12-07T00:00:00+00:00")
    asyncio.run(sync_connector(conn, c))
    assert item["id"] not in {i["id"] for i in store.list_items(conn)}


def test_auth_error_recorded_honestly(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    err = ConnectorError(ConnectorHealth("needs_auth", "HTTP 401: Bad credentials"))
    out = asyncio.run(sync_connector(conn, GitHubConnector(FakeTransport(error=err))))
    assert out.health.state == "needs_auth"
    (row,) = store.list_connectors(conn)
    assert row["health"] == "needs_auth" and "401" in row["health_msg"]
    assert row["last_sync_at"] is None


def test_no_transport_needs_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("homebase.connectors.github.shutil.which", lambda _: None)
    monkeypatch.setattr("homebase.connectors.github.get_secret", lambda _: None)
    h = asyncio.run(GitHubConnector().health())
    assert h.state == "needs_auth" and "gh" in (h.message or "")


@pytest.mark.parametrize(
    "status,msg,state",
    [
        (401, "Bad credentials", "needs_auth"),
        (403, "Resource not accessible", "forbidden"),
        (429, "slow down", "rate_limited"),
        (None, "API rate limit exceeded for user", "rate_limited"),
        (500, "boom", "error"),
    ],
)
def test_health_mapping(status: int | None, msg: str, state: str) -> None:
    assert health_for_status(status, msg).state == state


# ---------- HTTP (PAT) transport against a mock server ----------


def _http(handler: Any) -> HttpTransport:
    client = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )
    return HttpTransport("t0k3n", client=client)


def test_http_transport_ok_and_errors() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/graphql":
            return httpx.Response(200, json=graphql_fixture())
        if req.url.path == "/user":
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(
            403, json={"message": "API rate limit exceeded"}, headers={"x-ratelimit-remaining": "0"}
        )

    t = _http(handler)
    assert asyncio.run(t.graphql("q", {}))["data"]["viewer"]["login"] == "me-dev"
    assert asyncio.run(t.check()).state == "needs_auth"
    with pytest.raises(ConnectorError) as ei:
        asyncio.run(t.rest("notifications"))
    assert ei.value.health.state == "rate_limited"


# ---------- gh CLI transport against a stub binary ----------

GH_STUB = r"""
import json, sys, pathlib
args = sys.argv[1:]
here = pathlib.Path(__file__).parent
if args[:2] == ["auth", "status"]:
    print("github.com\n  Logged in to github.com account me-dev (keyring)"); sys.exit(0)
(here / "gh_argv.json").write_text(json.dumps({"argv": args, "stdin": sys.stdin.read()}))
if MODE == "fail":
    sys.stderr.write("gh: Bad credentials (HTTP 401)\n"); sys.exit(1)
print(open(FIXTURE).read())
"""


def _gh_stub(tmp: Path, mode: str) -> str:
    script = tmp / "gh_stub.py"
    script.write_text(
        GH_STUB.replace("MODE", repr(mode)).replace(
            "FIXTURE", repr(str(FIX / "github_graphql.json"))
        )
    )
    if sys.platform == "win32":
        launcher = tmp / "gh.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        launcher = tmp / "gh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return str(launcher)


def test_gh_transport_uses_stdin_body(tmp_path: Path) -> None:
    t = GhCliTransport(_gh_stub(tmp_path, "ok"))
    assert asyncio.run(t.check()) == ConnectorHealth("ok", "via gh as me-dev")
    data = asyncio.run(t.graphql("query { viewer { login } }", {"n": 3}))
    assert data["data"]["viewer"]["login"] == "me-dev"
    rec = json.loads((tmp_path / "gh_argv.json").read_text())
    assert rec["argv"] == ["api", "--hostname", "github.com", "graphql", "--input", "-"]
    assert json.loads(rec["stdin"])["variables"] == {"n": 3}


def test_gh_transport_maps_http_errors(tmp_path: Path) -> None:
    t = GhCliTransport(_gh_stub(tmp_path, "fail"))
    with pytest.raises(ConnectorError) as ei:
        asyncio.run(t.graphql("q", {}))
    assert ei.value.health.state == "needs_auth"


# ---------- GitHub Enterprise hosts ----------


def test_hosts_api_urls_and_secrets() -> None:
    from homebase.connectors.github import api_urls, normalize_host, pat_secret

    assert normalize_host("https://GHE.corp.com/") == "ghe.corp.com"
    assert normalize_host(None) == "github.com" and normalize_host("") == "github.com"
    with pytest.raises(ValueError):
        normalize_host("ghe.corp.com/path")
    assert api_urls("github.com") == ("https://api.github.com", "https://api.github.com/graphql")
    assert api_urls("ghe.corp.com") == (
        "https://ghe.corp.com/api/v3",
        "https://ghe.corp.com/api/graphql",
    )
    assert api_urls("acme.ghe.com") == (
        "https://api.acme.ghe.com",
        "https://api.acme.ghe.com/graphql",
    )
    assert pat_secret("github.com") == "github_pat"
    assert pat_secret("ghe.corp.com") == "github_pat:ghe.corp.com"


def test_enterprise_links_only_from_the_configured_host() -> None:
    api = "https://ghe.corp.com/api/v3/repos/o/r/pulls/3"
    assert api_to_html_url(api, None, "ghe.corp.com") == "https://ghe.corp.com/o/r/pull/3"
    cloud = "https://api.acme.ghe.com/repos/o/r/issues/9"
    assert api_to_html_url(cloud, None, "acme.ghe.com") == "https://acme.ghe.com/o/r/issues/9"
    assert api_to_html_url(api, "fallback", "github.com") == "fallback"  # other host: refused


def test_http_transport_targets_the_enterprise_api() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json=graphql_fixture())

    client = httpx.AsyncClient(
        base_url="https://ghe.corp.com/api/v3", transport=httpx.MockTransport(handler)
    )
    t = HttpTransport("t0k3n", client=client, host="ghe.corp.com")
    asyncio.run(t.graphql("q", {}))
    assert seen == ["https://ghe.corp.com/api/graphql"]  # not /api/v3/graphql


def test_gh_transport_passes_the_host(tmp_path: Path) -> None:
    t = GhCliTransport(_gh_stub(tmp_path, "ok"), host="ghe.corp.com")
    asyncio.run(t.rest("notifications"))
    rec = json.loads((tmp_path / "gh_argv.json").read_text())
    assert rec["argv"] == ["api", "--hostname", "ghe.corp.com", "notifications"]
