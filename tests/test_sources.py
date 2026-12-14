from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from homebase import store
from homebase.connectors.base import ConnectorError
from homebase.connectors.mcp_generic import (
    McpConnector,
    McpSourceConfig,
    dig,
    load_mapper,
    records_from,
    to_item,
)
from homebase.connectors.rss import Feed, RssConnector, parse_feed, text_of
from homebase.db import open_db
from homebase.server import create_app
from homebase.settings import load_config
from homebase.sync import sync_connector

from .conftest import BASE, PORT, TOKEN

FIX = Path(__file__).parent / "fixtures"
SERVER = {"command": sys.executable, "args": [str(FIX / "mcp_tickets_server.py")]}
JIRA = {
    "name": "jira",
    "server": "tickets",
    "tool": "search_issues",
    "args": {"jql": "assignee = currentUser()"},
    "kind": "ticket",
    "map": {
        "external_id": "key",
        "title": "fields.summary",
        "url": "self",
        "received_at": "fields.updated",
        "author": "fields.reporter.displayName",
        "body": "fields.description",
    },
}

# ---------------------------------------------------------------- MCP: pure parts


def test_dig_and_records() -> None:
    rec = {"a": {"b": [{"c": 1}]}}
    assert dig(rec, "a.b.0.c") == 1 and dig(rec, "a.x.y") is None
    assert records_from({"result": [{"k": 1}, "junk"]}, None) == [{"k": 1}]
    assert records_from({"data": {"issues": [{"k": 2}]}}, "data.issues") == [{"k": 2}]
    assert records_from({"single": True}, None) == [{"single": True}]


def test_config_validation() -> None:
    with pytest.raises(ValueError, match="missing"):
        McpSourceConfig.from_dict({"name": "x"})
    with pytest.raises(ValueError, match="map"):
        McpSourceConfig.from_dict({"name": "x", "server": "s", "tool": "t"})


def test_to_item_requires_id_and_title() -> None:
    cfg = McpSourceConfig.from_dict(JIRA)
    assert to_item(cfg, {"fields": {"summary": "no key"}}, None) is None
    item = to_item(cfg, {"key": "A-1", "fields": {"summary": "S", "updated": 1765100000000}}, None)
    assert item and item.source == "jira" and item.received_at.year == 2025


def test_mapper_plugin(tmp_path: Path) -> None:
    (tmp_path / "mappers").mkdir()
    (tmp_path / "mappers" / "linear.py").write_text(
        "def map(r):\n"
        "    if r.get('state') == 'done':\n        return None\n"
        "    return {'external_id': r['id'], 'title': r['name'], 'kind': 'ticket'}\n"
    )
    fn = load_mapper(tmp_path, "linear")
    cfg = McpSourceConfig.from_dict({**JIRA, "map": {}, "mapper": "linear"})
    assert to_item(cfg, {"id": "L-1", "name": "Ship it"}, fn).title == "Ship it"  # type: ignore[union-attr]
    assert to_item(cfg, {"id": "L-2", "name": "x", "state": "done"}, fn) is None
    with pytest.raises(ValueError):
        load_mapper(tmp_path, "../evil")


# ---------------------------------------------------------------- MCP: real stdio server


def mcp(tmp_path: Path, **overrides: Any) -> McpConnector:
    return McpConnector(
        McpSourceConfig.from_dict({**JIRA, **overrides}), tmp_path, servers={"tickets": SERVER}
    )


def test_real_mcp_server_roundtrip_and_reconcile(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "t.db")
    c = mcp(tmp_path)
    assert asyncio.run(c.health()).state == "ok"
    out = asyncio.run(sync_connector(conn, c))
    assert out.health.state == "ok"
    items = {i["external_id"]: i for i in store.list_items(conn)}
    assert set(items) == {"OPS-12", "OPS-15"}
    ops12 = items["OPS-12"]
    assert ops12["source"] == "jira" and ops12["kind"] == "ticket"
    assert ops12["title"] == "Rotate staging credentials" and ops12["author"] == "Sam R"
    assert ops12["url"] == "https://jira.example.com/browse/OPS-12"


def test_plain_text_tool_and_tool_errors(tmp_path: Path) -> None:
    text = asyncio.run(
        mcp(tmp_path, tool="notes", args={}, map={"external_id": "title", "title": "title"}).fetch(
            None, None
        )
    )
    assert [i.title for i in text.items] == ["Quarterly planning starts Monday"]
    with pytest.raises(ConnectorError) as ei:
        asyncio.run(mcp(tmp_path, tool="broken", args={}).fetch(None, None))
    assert "Error executing tool broken" in (ei.value.health.message or "")  # server-provided text


def test_missing_server_and_command(tmp_path: Path) -> None:
    c = McpConnector(McpSourceConfig.from_dict(JIRA), tmp_path, servers={})
    assert "not found" in (asyncio.run(c.health()).message or "")
    c2 = McpConnector(
        McpSourceConfig.from_dict(JIRA),
        tmp_path,
        servers={"tickets": {"command": "definitely-not-a-binary-xyz"}},
    )
    assert asyncio.run(c2.health()).state == "error"


def test_mcp_json_and_config_in_app(tmp_path: Path) -> None:
    (tmp_path / "mcp.json").write_text(json.dumps({"mcpServers": {"tickets": SERVER}}))
    cfg_lines = ["[[connectors.mcp]]"] + [
        f"{k} = {json.dumps(v)}" for k, v in JIRA.items() if k not in ("args", "map")
    ]
    cfg_lines += [
        'args = { jql = "assignee = currentUser()" }',
        'map = { external_id = "key", title = "fields.summary" }',
        "",
        "[[connectors.mcp]]",
        'name = "half"',
    ]
    (tmp_path / "config.toml").write_text("\n".join(cfg_lines) + "\n")
    app = create_app(load_config(tmp_path), token=TOKEN, port=PORT, scheduler_loop=False)
    with TestClient(app, base_url=BASE) as c:
        rows = {
            r["id"]: r
            for r in c.post(
                "/api/connectors/mcp:half/check", headers={"X-Homebase-Token": TOKEN}
            ).json()
        }
        assert rows["mcp:half"]["health"] == "error" and "missing" in rows["mcp:half"]["health_msg"]
        assert rows["mcp:jira"]["enabled"] is True  # declared in config: on
        run = c.post("/api/jobs/sync:mcp:jira/run", headers={"X-Homebase-Token": TOKEN}).json()
        assert run["status"] == "ok" and run["items_out"] == 2
        c.patch(
            "/api/connectors/mcp:jira",
            headers={"X-Homebase-Token": TOKEN},
            json={"ai_allowed": False},
        )
        assert c.get("/api/settings").json()["connectors.mcp:jira.ai_allowed"] is False

    from homebase.settings import RuntimeSettings, ai_allowed_for_source

    conn = open_db(load_config(tmp_path).db_path)
    assert ai_allowed_for_source(RuntimeSettings(conn, load_config(tmp_path)), "jira") is False


# ---------------------------------------------------------------- RSS / Atom

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Acme blog</title>
<item><title>Office closed Dec 24-26</title><link>https://blog.example.com/closed</link>
<guid>post-1</guid><pubDate>Mon, 07 Dec 2026 15:00:00 GMT</pubDate>
<description>&lt;p&gt;Enjoy the &lt;b&gt;break&lt;/b&gt;!&lt;/p&gt;</description></item>
<item><title>No guid</title><link>https://blog.example.com/2</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>Status</title><entry><title>Resolved: elevated API latency</title><id>tag:status,1</id>
<link rel="alternate" href="https://status.example.com/1"/><updated>2026-12-07T09:42:00Z</updated>
<summary>Latency is back to normal.</summary></entry></feed>"""


def test_parse_rss_and_atom() -> None:
    items = parse_feed(Feed("blog", "u"), RSS)
    assert [i.external_id for i in items] == ["blog:post-1", "blog:https://blog.example.com/2"]
    assert items[0].body == "Enjoy the break!" and items[0].received_at.hour == 15
    assert items[0].author == "blog" and items[0].kind == "announcement"
    (a,) = parse_feed(Feed("status", "u"), ATOM)
    assert a.url == "https://status.example.com/1" and a.received_at.minute == 42
    with pytest.raises(ConnectorError):
        parse_feed(Feed("bad", "u"), b"<html>not xml")
    assert text_of("a &amp; <i>b</i><br>c") == "a & b\nc"


def test_rss_connector_errors_and_partial_failure() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return {
            "/ok": httpx.Response(200, content=RSS),
            "/atom": httpx.Response(200, content=ATOM),
            "/gone": httpx.Response(404),
            "/big": httpx.Response(200, content=b"x" * 3_000_000),
        }[req.url.path]

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    feeds = [
        Feed("blog", "https://x/ok"),
        Feed("dead", "https://x/gone"),
        Feed("huge", "https://x/big"),
    ]
    c = RssConnector(feeds, client)
    out = asyncio.run(c.fetch(None, None))
    assert len(out.items) == 2  # the healthy feed still lands
    health = asyncio.run(c.health())
    assert health.state == "ok" and "dead: HTTP 404" in (health.message or "")
    assert "over 2 MB" in (health.message or "")
    all_bad = RssConnector([Feed("dead", "https://x/gone")], client)
    with pytest.raises(ConnectorError):
        asyncio.run(all_bad.fetch(None, None))
    assert asyncio.run(RssConnector([]).health()).state == "needs_auth"
