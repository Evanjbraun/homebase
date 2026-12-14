"""News: new posts from applied-AI labs and blogs, for the News card.

Two steps, so collection keeps working when AI is off or outside its hours:

1. Collect (here, plain HTTP, no AI). Each source is an RSS/Atom feed, or a sitemap for
   sites without a feed. Sitemap `lastmod` changes on any edit, so a sitemap page counts
   only by the published date on the page itself. Posts older than the look-back window
   (7 days) are ignored, so the first run goes back a week and later runs see only what
   is new. Every URL is stored once and never judged twice.
2. Filter (brain/news.py): one cheap, zero-tool model call keeps the posts that match
   your interests.

Only the link, title, date, and source are kept. A short summary is held while a post
waits for the filter, then cleared. Dropped posts keep only their link.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .brain.cheap import CHEAP_MODEL
from .connectors.rss import parse_date, parse_entries
from .db import utcnow
from .settings import Config

log = logging.getLogger("homebase.news")

LOOKBACK_DAYS = 7
DEFAULT_SCHEDULE = ["0 8,12,16 * * *"]  # three times a day, inside default working hours
# Cheap model per provider for the filter; other providers use their CLI default.
DEFAULT_MODEL = CHEAP_MODEL  # the News filter is high-volume work: see brain/cheap.py
MAX_FEED_BYTES = 10 * 1024 * 1024  # METR's full-text feed is about 5 MB
MAX_PAGE_BYTES = 512 * 1024  # titles and dates live in <head>
MAX_SITEMAPS = 5  # child sitemaps followed from a sitemap index
MAX_PAGE_FETCHES = 15  # per source per run; the rest wait for the next run
CONCURRENCY = 6
TIMEOUT_S = 20
SNIPPET_CHARS = 300
KEEP_DAYS = 90
DROPPED_DAYS = 30
LIST_LIMIT = 60
USER_AGENT = "homebase-local (feed reader)"

TOPICS = {
    "agents": "Agents",
    "evals": "Evals",
    "security": "Security",
    "coding": "Coding agents",
    "infra": "Infra",
    "context": "Context",
    "models": "Models",
    "research": "Research",
    "case_study": "Case study",
}

# What the filter keeps by default: the applied/agent side of
# frontier AI. Override with [news] interests = [...] in config.toml.
DEFAULT_INTERESTS = [
    "Agent harnesses: tool use and tool design, context engineering, memory, sub-agents, "
    "orchestration, MCP and other agent protocols",
    "Evals: benchmarks and whether they are valid, graders and LLM judges, error analysis, "
    "statistics for comparing models or agents",
    "Agent security and guardrails: prompt injection, sandboxing, permissions, containment, "
    "red-teaming",
    "Coding agents and software factories: Claude Code, Codex, Cursor and similar tools, "
    "verification, CI, code review by agents",
    "Cloud agents and agent infrastructure: sandboxes, durable or long-running execution, "
    "observability, cost and latency",
    "Retrieval and context construction for LLM applications",
    "Model releases, pricing, and API features that change how agents are built",
    "Research on agent behavior: reliability, reward hacking, evaluation awareness, "
    "multi-agent results",
    "Case studies from engineering teams that built, measured, and shipped AI systems",
]


@dataclass(frozen=True)
class NewsSource:
    name: str
    url: str
    kind: str = "feed"  # "feed" (RSS/Atom) or "sitemap"
    include: tuple[str, ...] = ()  # sitemap only: URL prefixes of posts


DEFAULT_SOURCES: tuple[NewsSource, ...] = (
    # Frontier labs
    NewsSource("OpenAI", "https://openai.com/news/rss.xml"),
    NewsSource(
        "Anthropic",
        "https://www.anthropic.com/sitemap.xml",
        "sitemap",
        ("https://www.anthropic.com/news/", "https://www.anthropic.com/research/"),
    ),
    NewsSource("Claude blog", "https://claude.com/blog/rss.xml"),
    NewsSource("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    NewsSource(
        "xAI", "https://spacexsi.com/sitemap.xml", "sitemap", ("https://spacexsi.com/news/",)
    ),
    # Teams shipping agents
    NewsSource("LangChain", "https://blog.langchain.com/rss.xml"),
    NewsSource("Ramp Engineering", "https://engineering.ramp.com/rss.xml"),
    NewsSource("Cursor", "https://cursor.com/changelog/rss.xml"),
    NewsSource("Amp", "https://ampcode.com/news.rss"),
    NewsSource(
        "Cognition", "https://cognition.ai/sitemap.xml", "sitemap", ("https://cognition.com/blog/",)
    ),
    NewsSource("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    NewsSource("GitHub AI & ML", "https://github.blog/ai-and-ml/feed/"),
    # Practitioners
    NewsSource("Simon Willison", "https://simonwillison.net/atom/entries/"),
    NewsSource("Hamel Husain", "https://hamel.dev/index.xml"),
    NewsSource("Eugene Yan", "https://eugeneyan.com/rss/"),
    NewsSource("Latent Space", "https://www.latent.space/feed"),
    NewsSource("Phil Schmid", "https://www.philschmid.de/rss"),
    # Measurement and research
    NewsSource("METR", "https://metr.org/feed.xml"),
    NewsSource("Epoch AI", "https://epochai.substack.com/feed"),
    NewsSource("Interconnects", "https://www.interconnects.ai/feed"),
)


def sources_from_config(raw: dict[str, Any]) -> tuple[list[NewsSource], list[str]]:
    """[[news.sources]] replaces the defaults when present. Returns (sources, problems)."""
    entries = raw.get("sources")
    if entries is None:
        return list(DEFAULT_SOURCES), []
    if not isinstance(entries, list):
        return list(DEFAULT_SOURCES), ["[[news.sources]] must be a list of tables"]
    out: list[NewsSource] = []
    problems: list[str] = []
    for i, e in enumerate(entries):
        name = e.get("name") if isinstance(e, dict) else None
        url = e.get("url") if isinstance(e, dict) else None
        kind = e.get("kind", "feed") if isinstance(e, dict) else None
        include = e.get("include", []) if isinstance(e, dict) else None
        if not (isinstance(name, str) and name and isinstance(url, str) and _http(url)):
            problems.append(f"news source {i + 1}: needs a name and an http(s) url")
        elif kind not in ("feed", "sitemap"):
            problems.append(f"{name}: kind must be 'feed' or 'sitemap'")
        elif kind == "sitemap" and not (
            isinstance(include, list) and include and all(_http(str(p)) for p in include)
        ):
            problems.append(f'{name}: a sitemap source needs include = ["https://…/blog/"]')
        elif not e.get("enabled", True):
            continue
        else:
            out.append(NewsSource(name, url, kind, tuple(str(p) for p in include or ())))
    return out, problems


# ---------- URLs and pages ----------

_TRACKING = re.compile(r"^(utm_|ref$|ref_src$|source$)", re.I)


def _http(url: str | None) -> bool:
    return bool(url) and urlsplit(str(url)).scheme in ("http", "https")


def normalize_url(url: str) -> str:
    """One key per post: no fragment, no tracking parameters, no trailing slash."""
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING.match(k)])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def public_host(url: str) -> bool:
    """Refuse loopback/private targets: page fetches follow URLs that came from the web."""
    host = (urlsplit(url).hostname or "").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a name, not an address
    return ip.is_global


def humanize_slug(url: str) -> str:
    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    words = re.sub(r"[-_]+", " ", slug).strip()
    return words[:1].upper() + words[1:] if words else url


_META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
_TIME_TAG = re.compile(r"<time[^>]+datetime=[\"']([^\"']+)[\"']", re.I)
_TAG = re.compile(r"<[^>]+>")


def _ld(key: str, html_text: str) -> str | None:
    """A string value from JSON-LD (e.g. "headline"), with JSON escapes decoded."""
    m = re.search(rf"\"{key}\"\s*:\s*(\"(?:[^\"\\]|\\.)*\")", html_text)
    if not m:
        return None
    try:
        return str(json.loads(m.group(1)))
    except ValueError:
        return None


@dataclass(frozen=True)
class PageMeta:
    title: str | None
    description: str | None
    published: datetime | None


def page_meta(html_text: str) -> PageMeta:
    """Title, description, and published date from a page's <head>, robust to attribute order.

    Some CMSs leave <title> and og:title empty and put the title only in JSON-LD or <h1>.
    """
    metas: dict[str, str] = {}
    for tag in _META_TAG.findall(html_text):
        attrs = {k.lower(): a or b for k, a, b in _ATTR.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and attrs.get("content", "").strip() and key not in metas:
            metas[key] = attrs["content"]

    def clean(s: str | None) -> str | None:
        s = re.sub(r"\s+", " ", unescape(_TAG.sub("", s or ""))).strip()
        return s or None

    def found(pattern: re.Pattern[str]) -> str | None:
        m = pattern.search(html_text)
        return m.group(1) if m else None

    title = next(
        filter(
            None,
            (
                clean(metas.get("og:title")),
                clean(metas.get("twitter:title")),
                clean(_ld("headline", html_text)),
                clean(found(_TITLE_TAG)),
                clean(found(_H1)),
            ),
        ),
        None,
    )
    description = clean(metas.get("description")) or clean(metas.get("og:description"))
    published = (
        parse_date(metas.get("article:published_time"))
        or parse_date(_ld("datePublished", html_text))
        or parse_date(found(_TIME_TAG))
    )
    return PageMeta(title, description, published)


# ---------- fetching ----------


class FetchError(Exception):
    pass


class Fetcher(Protocol):
    async def get(self, url: str, max_bytes: int, *, truncate: bool = False) -> bytes: ...


class HttpFetcher:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=TIMEOUT_S, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )

    async def get(self, url: str, max_bytes: int, *, truncate: bool = False) -> bytes:
        """The body, up to max_bytes. Over the cap: an error, or (truncate) the first part."""
        try:
            async with self._client.stream("GET", url) as r:
                if not r.is_success:
                    raise FetchError(f"HTTP {r.status_code}")
                chunks: list[bytes] = []
                size = 0
                async for chunk in r.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= max_bytes:
                        if not truncate:
                            raise FetchError(f"over {max_bytes // (1024 * 1024)} MB")
                        break
                return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc


# ---------- collection ----------


@dataclass
class Candidate:
    source: str
    url: str
    title: str | None
    snippet: str
    published: datetime | None
    status: str = "pending"  # "dropped" = seen but out of the window (never shown)


@dataclass
class CollectOutcome:
    new: int = 0
    checked: int = 0
    failing: dict[str, str] = field(default_factory=dict)

    @property
    def all_failed(self) -> bool:
        return self.checked > 0 and len(self.failing) == self.checked


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


class NewsService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        *,
        fetcher: Fetcher | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        cfg = config.raw.get("news", {}) if isinstance(config.raw.get("news"), dict) else {}
        self.conn = conn
        self.now = now
        if config.demo:
            from .news_demo import DEMO_SOURCES, DemoFetcher

            self.sources: list[NewsSource] = list(DEMO_SOURCES)
            self.problems: list[str] = []
            self.fetcher: Fetcher = fetcher or DemoFetcher(now)
        else:
            self.sources, self.problems = sources_from_config(cfg)
            self.fetcher = fetcher or HttpFetcher()
        interests = cfg.get("interests")
        self.interests: list[str] = (
            [str(i) for i in interests]
            if isinstance(interests, list) and interests
            else DEFAULT_INTERESTS
        )
        self.lookback_days = int(cfg.get("lookback_days", LOOKBACK_DAYS))
        self.enabled_default = config.demo or bool(cfg.get("enabled", False))
        schedule = cfg.get("schedule")
        self.schedule: list[str] = (
            [schedule] if isinstance(schedule, str) else list(schedule or DEFAULT_SCHEDULE)
        )
        self.model: str | None = cfg.get("model") or None

    def model_for(self, provider_id: str, job_model: str | None) -> str | None:
        return job_model or self.model or DEFAULT_MODEL.get(provider_id)

    # ----- collect -----

    async def collect(self) -> CollectOutcome:
        now = self.now()
        since = now - timedelta(days=self.lookback_days)
        known = {r[0] for r in self.conn.execute("SELECT url FROM news_items")}
        seen_ok = {
            r["name"]
            for r in self.conn.execute("SELECT name FROM news_sources WHERE last_ok_at IS NOT NULL")
        }
        first = {s.name: s.name not in seen_ok for s in self.sources}
        gate = asyncio.Semaphore(CONCURRENCY)

        async def one(src: NewsSource) -> tuple[NewsSource, list[Candidate] | str]:
            async with gate:
                try:
                    if src.kind == "sitemap":
                        found = await self._sitemap(src, known, since, first[src.name])
                    else:
                        found = await self._feed(src, known, since, first[src.name])
                    return src, found
                except FetchError as exc:
                    return src, str(exc)
                except (ET.ParseError, ValueError) as exc:
                    return src, f"not a valid {src.kind} ({exc})"

        results = await asyncio.gather(*(one(s) for s in self.sources))
        out = CollectOutcome(checked=len(self.sources))
        stamp = utcnow()
        self.conn.execute("BEGIN")
        try:
            for src, found in results:
                if isinstance(found, str):
                    out.failing[src.name] = found
                    self.conn.execute(
                        "INSERT INTO news_sources (name, last_checked_at, error) VALUES (?, ?, ?)"
                        " ON CONFLICT(name) DO UPDATE SET"
                        " last_checked_at = excluded.last_checked_at, error = excluded.error",
                        (src.name, stamp, found[:300]),
                    )
                    continue
                for c in found:
                    cur = self.conn.execute(
                        "INSERT OR IGNORE INTO news_items (url, source, title, snippet,"
                        " published_at, found_at, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            c.url,
                            c.source,
                            c.title if c.status == "pending" else None,
                            c.snippet[:SNIPPET_CHARS] if c.status == "pending" else None,
                            _iso(c.published),
                            stamp,
                            c.status,
                        ),
                    )
                    if cur.rowcount and c.status == "pending":
                        out.new += 1
                self.conn.execute(
                    "INSERT INTO news_sources (name, last_checked_at, last_ok_at, error)"
                    " VALUES (?, ?, ?, NULL) ON CONFLICT(name) DO UPDATE SET"
                    " last_checked_at = excluded.last_checked_at,"
                    " last_ok_at = excluded.last_ok_at, error = NULL",
                    (src.name, stamp, stamp),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return out

    async def _feed(
        self, src: NewsSource, known: set[str], since: datetime, first: bool
    ) -> list[Candidate]:
        entries = parse_entries(await self.fetcher.get(src.url, MAX_FEED_BYTES))
        found: list[Candidate] = []
        fetches = 0
        for e in entries:
            if not _http(e.url):
                continue
            url = normalize_url(str(e.url))
            if url in known:
                continue
            known.add(url)
            published = e.published or e.updated
            if published is None:
                # Undated: on the first look it's old news we can't date; mark it seen.
                # Later, an undated link we haven't seen is new as of now.
                if first:
                    found.append(Candidate(src.name, url, None, "", None, "dropped"))
                    continue
                published = self.now()
            if published < since:
                continue
            title: str | None = e.title
            if not title and fetches < MAX_PAGE_FETCHES and public_host(url):
                fetches += 1
                meta = await self._page(url)
                title = meta.title if meta else None
            found.append(
                Candidate(src.name, url, title or humanize_slug(url), e.summary, published)
            )
        return found

    async def _sitemap(
        self, src: NewsSource, known: set[str], since: datetime, first: bool
    ) -> list[Candidate]:
        indexes = {normalize_url(p) for p in src.include}
        found: list[Candidate] = []
        posts: list[tuple[str, datetime | None]] = []
        for loc, lastmod in await self._sitemap_urls(src, since):
            url = normalize_url(loc)
            if url in known or url in indexes or not any(loc.startswith(p) for p in src.include):
                continue
            if lastmod is not None and lastmod < since:
                continue  # unchanged since before the window: can't be a new post
            if lastmod is None and first:
                known.add(url)  # undated on the first look: old, mark it seen
                found.append(Candidate(src.name, url, None, "", None, "dropped"))
                continue
            posts.append((url, lastmod))
        fetches = 0
        epoch = datetime.min.replace(tzinfo=UTC)
        for url, _ in sorted(posts, key=lambda p: p[1] or epoch, reverse=True):
            if fetches >= MAX_PAGE_FETCHES:
                break  # the rest wait for the next run
            fetches += 1
            meta = await self._page(url)
            if meta is None:
                continue  # fetch failed: try again next run
            known.add(url)
            if meta.published is None or meta.published < since:
                # No date on the page (an index or team page) or an old post that was edited.
                found.append(Candidate(src.name, url, None, "", meta.published, "dropped"))
                continue
            found.append(
                Candidate(
                    src.name,
                    url,
                    meta.title or humanize_slug(url),
                    meta.description or "",
                    meta.published,
                )
            )
        return found

    async def _sitemap_urls(
        self, src: NewsSource, since: datetime
    ) -> list[tuple[str, datetime | None]]:
        root = ET.fromstring(await self.fetcher.get(src.url, MAX_FEED_BYTES))
        if root.tag.endswith("sitemapindex"):
            children = [
                (loc, parse_date(_child_text(sm, "lastmod")))
                for sm in root
                if (loc := _child_text(sm, "loc"))
            ]
            children = [c for c in children if c[1] is None or c[1] >= since][:MAX_SITEMAPS]
            out: list[tuple[str, datetime | None]] = []
            for loc, _ in children:
                if _http(loc) and public_host(loc):
                    child = ET.fromstring(await self.fetcher.get(loc, MAX_FEED_BYTES))
                    out += _urlset(child)
            return out
        return _urlset(root)

    async def _page(self, url: str) -> PageMeta | None:
        try:
            body = await self.fetcher.get(url, MAX_PAGE_BYTES, truncate=True)  # <head> suffices
        except FetchError as exc:
            log.info("news: page %s: %s", url, exc)
            return None
        return page_meta(body.decode("utf-8", "replace"))

    # ----- filter support (brain/news.py) -----

    def pending(self, limit: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, source, title, snippet, published_at FROM news_items"
            " WHERE status = 'pending' ORDER BY published_at DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in rows]

    def pending_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM news_items WHERE status = 'pending'")
        return int(row.fetchone()[0])

    def apply_verdicts(
        self, batch_ids: list[int], verdicts: Mapping[int, tuple[bool, str]]
    ) -> tuple[int, int]:
        """Kept posts keep title + topic; dropped keep only the link. Returns (kept, judged).

        A post the model skipped stays pending once more, then is dropped.
        """
        now = utcnow()
        kept = judged = 0
        self.conn.execute("BEGIN")
        try:
            for item_id in batch_ids:
                verdict = verdicts.get(item_id)
                if verdict is None:
                    self.conn.execute(
                        "UPDATE news_items SET attempts = attempts + 1 WHERE id = ?", (item_id,)
                    )
                    self.conn.execute(
                        "UPDATE news_items SET status = 'dropped', title = NULL, snippet = NULL,"
                        " judged_at = ? WHERE id = ? AND attempts >= 2",
                        (now, item_id),
                    )
                    continue
                relevant, topic = verdict
                judged += 1
                if relevant:
                    kept += 1
                    self.conn.execute(
                        "UPDATE news_items SET status = 'kept', topic = ?, snippet = NULL,"
                        " judged_at = ? WHERE id = ?",
                        (topic if topic in TOPICS else None, now, item_id),
                    )
                else:
                    self.conn.execute(
                        "UPDATE news_items SET status = 'dropped', title = NULL, snippet = NULL,"
                        " topic = NULL, judged_at = ? WHERE id = ?",
                        (now, item_id),
                    )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return kept, judged

    # ----- reading -----

    def mark_opened(self, item_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE news_items SET opened_at = COALESCE(opened_at, ?)"
            " WHERE id = ? AND status = 'kept'",
            (utcnow(), item_id),
        )
        return bool(cur.rowcount)

    def prune(self) -> int:
        now = self.now()
        kept_cut = _iso(now - timedelta(days=KEEP_DAYS))
        drop_cut = _iso(now - timedelta(days=DROPPED_DAYS))
        cur = self.conn.execute(
            "DELETE FROM news_items"
            " WHERE (status = 'kept' AND COALESCE(published_at, found_at) < ?)"
            " OR (status = 'dropped' AND found_at < ?)",
            (kept_cut, drop_cut),
        )
        return cur.rowcount

    def public(self) -> dict[str, Any]:
        items = [
            dict(r)
            for r in self.conn.execute(
                "SELECT id, url, source, title, topic, published_at, found_at, opened_at"
                " FROM news_items WHERE status = 'kept'"
                " ORDER BY COALESCE(published_at, found_at) DESC, id DESC LIMIT ?",
                (LIST_LIMIT,),
            )
        ]
        health = {
            r["name"]: dict(r)
            for r in self.conn.execute(
                "SELECT name, last_checked_at, last_ok_at, error FROM news_sources"
            )
        }
        sources = [
            {
                "name": s.name,
                "url": s.url,
                "kind": s.kind,
                "error": (health.get(s.name) or {}).get("error"),
                "last_ok_at": (health.get(s.name) or {}).get("last_ok_at"),
            }
            for s in self.sources
        ]
        checked = [h["last_checked_at"] for h in health.values() if h["last_checked_at"]]
        return {
            "items": items,
            "pending": self.pending_count(),
            "sources": sources,
            "problems": self.problems,
            "last_checked_at": max(checked) if checked else None,
            "topics": TOPICS,
        }


def _child_text(el: ET.Element, name: str) -> str | None:
    for c in el:
        if c.tag.rsplit("}", 1)[-1] == name and c.text:
            return c.text.strip()
    return None


def _urlset(root: ET.Element) -> list[tuple[str, datetime | None]]:
    out = []
    for u in root:
        loc = _child_text(u, "loc")
        if loc and _http(loc):
            out.append((loc, parse_date(_child_text(u, "lastmod"))))
    return out
