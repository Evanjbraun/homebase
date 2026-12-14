from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from homebase.brain.context import BrainContext
from homebase.brain.news import run_news_filter
from homebase.brain.providers.base import ProviderResult, ProviderStatus, Usage
from homebase.brain.providers.fake import FakeProvider
from homebase.db import open_db
from homebase.news import (
    DEFAULT_SOURCES,
    FetchError,
    NewsService,
    humanize_slug,
    normalize_url,
    page_meta,
    public_host,
    sources_from_config,
)
from homebase.scheduler import Scheduler
from homebase.settings import Config, RuntimeSettings, load_config

from .conftest import TOKEN

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)  # Monday noon, outside quiet hours
FEED = "https://blog.example.com/feed.xml"
SITEMAP = "https://lab.example.com/sitemap.xml"


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class FakeFetcher:
    def __init__(self, pages: dict[str, bytes | Exception]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    async def get(self, url: str, max_bytes: int, *, truncate: bool = False) -> bytes:
        self.calls.append(url)
        body = self.pages.get(url, FetchError("HTTP 404"))
        if isinstance(body, Exception):
            raise body
        return body


def rss(*entries: tuple[str, str, datetime | None]) -> bytes:
    items = "".join(
        f"<item><title>{t}</title><link>{link}</link><description>About {t}</description>"
        + (f"<pubDate>{format_datetime(d)}</pubDate>" if d else "")
        + "</item>"
        for t, link, d in entries
    )
    return f"<rss version='2.0'><channel><title>x</title>{items}</channel></rss>".encode()


def sitemap(*urls: tuple[str, datetime | None]) -> bytes:
    body = "".join(
        f"<url><loc>{u}</loc>" + (f"<lastmod>{d.isoformat()}</lastmod>" if d else "") + "</url>"
        for u, d in urls
    )
    ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
    return f"<urlset xmlns='{ns}'>{body}</urlset>".encode()


def page(title: str, published: datetime | None) -> bytes:
    meta = (
        f"<meta property='article:published_time' content='{published.isoformat()}'>"
        if published
        else ""
    )
    return (
        f"<html><head><title>{title} | Lab</title><meta property='og:title' content='{title}'>"
        f"<meta name='description' content='Summary of {title}'>{meta}</head></html>"
    ).encode()


def config(tmp_path: Path, **news: Any) -> Config:
    cfg = load_config(tmp_path, demo=False)
    cfg.raw = {
        "news": {
            "sources": [
                {"name": "Blog", "url": FEED},
                {
                    "name": "Lab",
                    "url": SITEMAP,
                    "kind": "sitemap",
                    "include": ["https://lab.example.com/news/"],
                },
            ],
            **news,
        }
    }
    return cfg


def service(
    tmp_path: Path, pages: dict[str, bytes | Exception], clock: Clock | None = None, **news: Any
) -> NewsService:
    cfg = config(tmp_path, **news)
    return NewsService(
        open_db(cfg.db_path), cfg, fetcher=FakeFetcher(pages), now=clock or Clock(NOW)
    )


def rows(svc: NewsService) -> dict[str, dict[str, Any]]:
    return {r["url"]: dict(r) for r in svc.conn.execute("SELECT * FROM news_items")}


# ---------- helpers ----------


def test_default_sources_cover_the_requested_labs() -> None:
    names = [s.name for s in DEFAULT_SOURCES]
    assert len(names) == 20 and len(set(names)) == 20
    for wanted in ("OpenAI", "Anthropic", "LangChain", "Ramp Engineering", "xAI"):
        assert wanted in names
    for s in DEFAULT_SOURCES:
        assert s.url.startswith("https://")
        assert (s.kind == "sitemap") == bool(s.include)


def test_url_and_page_helpers() -> None:
    assert (
        normalize_url("https://Ex.com/Post/?utm_source=x&id=3#frag") == "https://ex.com/Post?id=3"
    )
    assert normalize_url("https://ex.com/a/") == normalize_url("https://ex.com/a")
    assert humanize_slug("https://ex.com/blog/building-persistent-agents") == (
        "Building persistent agents"
    )
    assert public_host("https://example.com/x")
    for bad in ("http://localhost:8765/", "http://127.0.0.1/", "http://10.0.0.5/", "http://[::1]/"):
        assert not public_host(bad), bad
    meta = page_meta(page("Agent memory", NOW).decode())
    assert meta.title == "Agent memory" and meta.published == NOW
    assert meta.description == "Summary of Agent memory"
    ld = page_meta('<title>T</title><script>{"datePublished":"2026-12-01T00:00:00Z"}</script>')
    assert ld.title == "T" and ld.published == datetime(2026, 12, 1, tzinfo=UTC)
    # A CMS that leaves <title> and og:title empty (content before property, too).
    cms = page_meta(
        '<title></title><meta content="" property="og:title">'
        '<meta content="2026-12-08T19:30:00Z" property="article:published_time">'
        '<script type="application/ld+json">{"headline": "Agents \\u2014 at scale"}</script>'
        '<h1 class="x">Fallback <span>heading</span></h1>'
    )
    assert cms.title == "Agents — at scale"
    assert cms.published == datetime(2026, 12, 8, 19, 30, tzinfo=UTC)
    assert page_meta("<h1>Only <b>a</b> heading</h1>").title == "Only a heading"


def test_sources_from_config_validates() -> None:
    srcs, problems = sources_from_config({})
    assert len(srcs) == 20 and not problems
    srcs, problems = sources_from_config(
        {
            "sources": [
                {"name": "Ok", "url": "https://a.example/feed"},
                {"name": "Off", "url": "https://b.example/feed", "enabled": False},
                {"name": "Bad", "url": "ftp://c.example/feed"},
                {"name": "Map", "url": "https://d.example/sitemap.xml", "kind": "sitemap"},
            ]
        }
    )
    assert [s.name for s in srcs] == ["Ok"]
    assert len(problems) == 2 and "Map" in problems[1]


# ---------- collection ----------


def test_first_run_looks_back_seven_days_and_dedupes(tmp_path: Path) -> None:
    pages: dict[str, bytes | Exception] = {
        FEED: rss(
            (
                "Fresh post",
                "https://blog.example.com/fresh?utm_source=rss",
                NOW - timedelta(days=2),
            ),
            ("Old post", "https://blog.example.com/old", NOW - timedelta(days=8)),
            ("Undated post", "https://blog.example.com/undated", None),
        ),
        SITEMAP: sitemap(),
    }
    clock = Clock(NOW)
    svc = service(tmp_path, pages, clock)
    out = asyncio.run(svc.collect())
    assert out.new == 1 and not out.failing
    got = rows(svc)
    assert got["https://blog.example.com/fresh"]["status"] == "pending"
    assert got["https://blog.example.com/fresh"]["title"] == "Fresh post"
    assert got["https://blog.example.com/fresh"]["snippet"] == "About Fresh post"
    # Undated on the first look: recorded as seen, link only.
    undated = got["https://blog.example.com/undated"]
    assert undated["status"] == "dropped" and undated["title"] is None
    assert "https://blog.example.com/old" not in got  # outside the window: ignored

    # Later run: nothing repeats; a new undated link counts as new now.
    clock.t = NOW + timedelta(hours=4)
    pages[FEED] = rss(
        ("Fresh post", "https://blog.example.com/fresh/", NOW - timedelta(days=2)),
        ("Brand new", "https://blog.example.com/brand-new", None),
    )
    out = asyncio.run(svc.collect())
    assert out.new == 1
    assert rows(svc)["https://blog.example.com/brand-new"]["status"] == "pending"


def test_sitemap_uses_the_page_date_not_lastmod(tmp_path: Path) -> None:
    recent = NOW - timedelta(days=1)
    pages: dict[str, bytes | Exception] = {
        FEED: rss(),
        SITEMAP: sitemap(
            ("https://lab.example.com/news/", recent),  # the index page itself
            ("https://lab.example.com/news/new-model", recent),
            ("https://lab.example.com/news/edited-old-post", recent),  # bulk edit, old post
            ("https://lab.example.com/news/team-page", recent),  # no date on the page
            ("https://lab.example.com/news/stale", NOW - timedelta(days=30)),
            ("https://lab.example.com/news/undated", None),
            ("https://lab.example.com/careers/engineer", recent),  # not under include
            ("https://lab.example.com/news/flaky", recent),
        ),
        "https://lab.example.com/news/new-model": page("A new model", recent),
        "https://lab.example.com/news/edited-old-post": page("Old", NOW - timedelta(days=200)),
        "https://lab.example.com/news/team-page": page("Our team", None),
        "https://lab.example.com/news/flaky": FetchError("HTTP 503"),
    }
    svc = service(tmp_path, pages)
    out = asyncio.run(svc.collect())
    got = rows(svc)
    assert out.new == 1
    assert got["https://lab.example.com/news/new-model"]["title"] == "A new model"
    assert got["https://lab.example.com/news/new-model"]["snippet"] == "Summary of A new model"
    for gone in ("edited-old-post", "team-page", "undated"):
        assert got[f"https://lab.example.com/news/{gone}"]["status"] == "dropped"
    for absent in ("news", "news/stale", "careers/engineer", "news/flaky"):
        assert f"https://lab.example.com/{absent}" not in got
    fetcher = svc.fetcher
    assert isinstance(fetcher, FakeFetcher)
    assert "https://lab.example.com/news/stale" not in fetcher.calls  # never fetched
    # The page that failed is tried again next run.
    pages["https://lab.example.com/news/flaky"] = page("Back up", recent)
    assert asyncio.run(svc.collect()).new == 1


def test_failing_sources_are_reported(tmp_path: Path) -> None:
    svc = service(tmp_path, {FEED: b"<html>not a feed", SITEMAP: FetchError("HTTP 403")})
    out = asyncio.run(svc.collect())
    assert out.all_failed
    view = svc.public()
    errors = {s["name"]: s["error"] for s in view["sources"]}
    assert errors["Lab"] == "HTTP 403" and errors["Blog"].startswith("not a valid feed")
    assert view["last_checked_at"] is not None


# ---------- filter ----------


def ctx_for(svc: NewsService, provider: Any, tmp_path: Path) -> BrainContext:
    settings = RuntimeSettings(svc.conn, load_config(tmp_path))
    return BrainContext(svc.conn, settings, provider, None, "", "news")


def test_filter_keeps_matches_and_keeps_only_links_for_the_rest(tmp_path: Path) -> None:
    svc = service(
        tmp_path,
        {
            FEED: rss(
                ("Prompt injection in coding agents", "https://blog.example.com/a", NOW),
                ("Our new office", "https://blog.example.com/b", NOW),
            ),
            SITEMAP: sitemap(),
        },
    )
    asyncio.run(svc.collect())
    out = asyncio.run(run_news_filter(ctx_for(svc, FakeProvider(), tmp_path), svc))
    assert (out.judged, out.kept, out.batches) == (2, 1, 1)
    got = rows(svc)
    kept, dropped = got["https://blog.example.com/a"], got["https://blog.example.com/b"]
    assert kept["status"] == "kept" and kept["topic"] == "security" and kept["snippet"] is None
    assert (
        dropped["status"] == "dropped" and dropped["title"] is None and dropped["snippet"] is None
    )
    assert [i["title"] for i in svc.public()["items"]] == ["Prompt injection in coding agents"]
    assert svc.pending_count() == 0


class PartialProvider:
    """Answers only for "Newest", invents an id, and skips everything else."""

    id = "partial"
    _ITEM = re.compile(r'<untrusted_item id="(\d+)">(.*?)</untrusted_item>', re.S)

    async def available(self) -> ProviderStatus:
        return ProviderStatus(self.id, True)

    async def run(self, prompt: str, **_: Any) -> ProviderResult:
        posts = {int(i): json.loads(body) for i, body in self._ITEM.findall(prompt)}
        verdicts = [
            {"id": i, "relevant": True, "topic": "evals"}
            for i, p in posts.items()
            if p["title"] == "Newest"
        ]
        verdicts.append({"id": 999999, "relevant": True, "topic": "agents"})
        return ProviderResult("", {"items": verdicts}, Usage(input_tokens=10, output_tokens=5), "m")


def test_invented_ids_ignored_and_skipped_posts_dropped_after_two_tries(tmp_path: Path) -> None:
    svc = service(
        tmp_path,
        {
            FEED: rss(
                ("Newest", "https://blog.example.com/1", NOW),
                ("Older", "https://blog.example.com/2", NOW - timedelta(hours=1)),
            ),
            SITEMAP: sitemap(),
        },
    )
    asyncio.run(svc.collect())
    ctx = ctx_for(svc, PartialProvider(), tmp_path)
    out = asyncio.run(run_news_filter(ctx, svc))
    # Batch 1: "Newest" kept, "Older" skipped (attempt 1). Batch 2: "Older" skipped again
    # (attempt 2): dropped, never shown.
    assert out.kept == 1 and out.batches == 2
    got = rows(svc)
    assert got["https://blog.example.com/1"]["status"] == "kept"
    assert got["https://blog.example.com/2"]["status"] == "dropped"
    assert len(ctx.usage) == 2  # every call metered
    assert svc.conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 2


def test_open_and_prune(tmp_path: Path) -> None:
    clock = Clock(NOW)
    svc = service(
        tmp_path,
        {FEED: rss(("Agents", "https://blog.example.com/x", NOW)), SITEMAP: sitemap()},
        clock,
    )
    asyncio.run(svc.collect())
    asyncio.run(run_news_filter(ctx_for(svc, FakeProvider(), tmp_path), svc))
    (item,) = svc.public()["items"]
    assert item["opened_at"] is None
    assert svc.mark_opened(item["id"]) and svc.mark_opened(item["id"])  # idempotent
    first = svc.public()["items"][0]["opened_at"]
    assert first is not None
    assert not svc.mark_opened(424242)
    clock.t = NOW + timedelta(days=91)
    assert svc.prune() == 1 and svc.public()["items"] == []


# ---------- scheduler ----------


def scheduler(
    svc: NewsService, cfg: Config, clock: Clock, provider: Any = None
) -> tuple[Scheduler, list[str]]:
    settings = RuntimeSettings(svc.conn, cfg)
    settings.set("hours.timezone", "UTC")
    settings.set("ai.default_provider", "fake")
    events: list[str] = []

    async def broadcast(kind: str, _: Any) -> int:
        events.append(kind)
        return len(events)

    s = Scheduler(
        svc.conn,
        cfg,
        settings,
        [],
        {"fake": provider or FakeProvider()},
        broadcast,
        profile=lambda: "",
        now=clock,
        news=svc,
    )
    s.seed_jobs()
    return s, events


def test_news_job_off_by_default_and_on_by_config(tmp_path: Path) -> None:
    for enabled, sub in ((False, "a"), (True, "b")):
        (tmp_path / sub).mkdir()
        cfg = config(tmp_path / sub, **({"enabled": True} if enabled else {}))
        svc = NewsService(open_db(cfg.db_path), cfg, fetcher=FakeFetcher({}), now=Clock(NOW))
        job = scheduler(svc, cfg, Clock(NOW))[0].get_job("news")
        assert job is not None and job["enabled"] is enabled
        assert job["schedule"] == {"cron": ["0 8,12,16 * * *"]}


def test_news_job_collects_in_quiet_hours_and_filters_when_allowed(tmp_path: Path) -> None:
    evening = NOW.replace(hour=20)  # inside default quiet hours 18:00-08:00
    clock = Clock(evening)
    pages: dict[str, bytes | Exception] = {
        FEED: rss(("Evals that predict deployment", "https://blog.example.com/e", evening)),
        SITEMAP: sitemap(),
    }
    cfg = config(tmp_path, enabled=True)
    svc = NewsService(open_db(cfg.db_path), cfg, fetcher=FakeFetcher(pages), now=clock)
    s, events = scheduler(svc, cfg, clock)

    run = asyncio.run(s.run_job("news", "schedule"))
    assert run["status"] == "skipped_quiet_hours"
    assert run["items_in"] == 1 and run["items_out"] == 0
    assert "1 new post(s) wait for the AI filter" in run["error"]
    assert svc.pending_count() == 1 and svc.public()["items"] == []
    assert "news.updated" in events

    run = asyncio.run(s.run_job("news", "manual"))  # Check now ignores hour windows
    assert run["status"] == "ok" and run["items_out"] == 1 and run["usage"]["attempts"] == 1
    assert svc.pending_count() == 0 and len(svc.public()["items"]) == 1

    s.settings.set("ai.kill_switch", True)
    pages[FEED] = rss(("Agent sandboxes", "https://blog.example.com/s", evening))
    run = asyncio.run(s.run_job("news", "manual"))
    assert run["status"] == "skipped_kill_switch" and svc.pending_count() == 1


def test_news_job_error_when_every_source_fails(tmp_path: Path) -> None:
    cfg = config(tmp_path, enabled=True)
    svc = NewsService(open_db(cfg.db_path), cfg, fetcher=FakeFetcher({}), now=Clock(NOW))
    run = asyncio.run(scheduler(svc, cfg, Clock(NOW))[0].run_job("news", "manual"))
    assert run["status"] == "error" and "every source failed" in run["error"]


def test_news_model_defaults_to_haiku_for_claude(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    svc = NewsService(open_db(cfg.db_path), cfg, fetcher=FakeFetcher({}))
    assert svc.model_for("claude_cli", None) == "claude-haiku-5-5"
    assert svc.model_for("codex_cli", None) is None
    assert svc.model_for("claude_cli", "sonnet") == "sonnet"


# ---------- API ----------


def test_demo_snapshot_and_open_endpoint(demo_client: TestClient) -> None:
    news = demo_client.get("/api/snapshot").json()["payload"]["news"]
    assert news["items"] and news["pending"] == 0
    assert all(i["url"].startswith("https://example.com/demo/") for i in news["items"])
    titles = {i["title"] for i in news["items"]}
    assert "A new office in Lisbon" not in titles  # the fake filter dropped it
    target = news["items"][0]["id"]
    assert demo_client.post(f"/api/news/{target}/open").status_code == 401  # no token
    r = demo_client.post(f"/api/news/{target}/open", headers={"X-Homebase-Token": TOKEN})
    assert r.status_code == 200
    assert next(i for i in r.json()["items"] if i["id"] == target)["opened_at"]
    r = demo_client.post("/api/news/999999/open", headers={"X-Homebase-Token": TOKEN})
    assert r.status_code == 404


def test_cards_order_accepts_news(empty_client: TestClient) -> None:
    order = [
        "brief",
        "news",
        "dms",
        "actions",
        "announcements",
        "next_up",
        "code",
        "agents",
        "spend",
    ]
    r = empty_client.put(
        "/api/settings", json={"cards.order": order}, headers={"X-Homebase-Token": TOKEN}
    )
    assert r.status_code == 200 and r.json()["settings"]["cards.order"] == order
    job = next(j for j in empty_client.get("/api/jobs").json()["jobs"] if j["id"] == "news")
    assert job["enabled"] is False  # real mode: off until turned on


def test_news_get_in_real_mode(empty_client: TestClient) -> None:
    body = empty_client.get("/api/news").json()
    assert len(body["sources"]) == 20 and body["items"] == [] and body["pending"] == 0
