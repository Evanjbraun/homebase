"""RSS 2.0 / Atom feeds for company blogs and status pages (announcements).

Parsed with the stdlib (no feedparser dependency). Responses are capped in size, and
Python's bundled expat (>= 2.4) refuses entity-expansion bombs. Read-only, no AI here.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .base import ConnectorError, ConnectorHealth, FetchResult, HealthState, RawItem

MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS_PER_FEED = 30
TIMEOUT_S = 20
ATOM = "{http://www.w3.org/2005/Atom}"
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class Feed:
    name: str
    url: str


def text_of(html_text: str | None) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>", "\n", html_text or "")
    return re.sub(r"[ \t]+", " ", html.unescape(_TAG_RE.sub("", s))).strip()


def parse_date(s: str | None) -> datetime | None:
    """RFC 822 (RSS) or RFC 3339 (Atom) date, always aware; None if missing or unreadable."""
    if not s:
        return None
    s = s.strip()
    try:
        dt = parsedate_to_datetime(s)  # RFC 822 (RSS)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))  # RFC 3339 (Atom)
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Entry:
    """One feed entry, before any source-specific mapping."""

    ident: str
    title: str
    url: str | None
    summary: str
    updated: datetime | None
    published: datetime | None


def parse_entries(xml_bytes: bytes) -> list[Entry]:
    """Every entry of an RSS 2.0 or Atom document, in feed order. Raises ET.ParseError."""
    root = ET.fromstring(xml_bytes)
    out: list[Entry] = []
    if root.tag == f"{ATOM}feed":
        for e in root.findall(f"{ATOM}entry"):
            link = next(
                (
                    ln.get("href")
                    for ln in e.findall(f"{ATOM}link")
                    if ln.get("rel", "alternate") == "alternate"
                ),
                None,
            )
            out.append(
                Entry(
                    ident=e.findtext(f"{ATOM}id") or link or e.findtext(f"{ATOM}title") or "",
                    title=text_of(e.findtext(f"{ATOM}title")),
                    url=link,
                    summary=text_of(
                        e.findtext(f"{ATOM}summary") or e.findtext(f"{ATOM}content") or ""
                    ),
                    updated=parse_date(e.findtext(f"{ATOM}updated")),
                    published=parse_date(e.findtext(f"{ATOM}published")),
                )
            )
    else:
        channel = root.find("channel")
        for e in channel.findall("item") if channel is not None else []:
            link = e.findtext("link")
            pub = parse_date(e.findtext("pubDate"))
            out.append(
                Entry(
                    ident=e.findtext("guid") or link or e.findtext("title") or "",
                    title=text_of(e.findtext("title")),
                    url=link,
                    summary=text_of(e.findtext("description")),
                    updated=pub,
                    published=pub,
                )
            )
    return out


def parse_feed(feed: Feed, xml_bytes: bytes) -> list[RawItem]:
    try:
        entries = parse_entries(xml_bytes)
    except ET.ParseError as exc:
        msg = f"{feed.name}: not a valid feed ({exc})"
        raise ConnectorError(ConnectorHealth("error", msg)) from None
    return [
        RawItem(
            source="rss",
            kind="announcement",
            external_id=f"{feed.name}:{e.ident}",
            author=feed.name,
            title=e.title or "(untitled)",
            body=e.summary,
            url=e.url,
            received_at=e.updated or e.published or datetime.now(UTC),
        )
        for e in entries[:MAX_ITEMS_PER_FEED]
    ]


class RssConnector:
    id = "rss"
    kinds = {"announcement"}

    def __init__(
        self, feeds: list[Feed], client: httpx.AsyncClient | None = None, enabled: bool = False
    ) -> None:
        self.feeds = feeds
        self.default_enabled = enabled
        self.failing: list[str] = []
        self._client = client or httpx.AsyncClient(
            timeout=TIMEOUT_S,
            follow_redirects=True,
            headers={"User-Agent": "homebase-local (feed reader)"},
        )

    async def health(self) -> ConnectorHealth:
        if not self.feeds:
            return ConnectorHealth(
                "needs_auth", "No feeds configured: add [[connectors.rss.feeds]]"
            )
        note = f" · failing: {'; '.join(self.failing)}" if self.failing else ""
        return ConnectorHealth("ok", f"{len(self.feeds)} feed(s){note}")

    async def _get(self, feed: Feed) -> bytes:
        def fail(state: HealthState, msg: str) -> ConnectorError:
            return ConnectorError(ConnectorHealth(state, f"{feed.name}: {msg}"))

        try:
            async with self._client.stream("GET", feed.url) as r:
                if r.status_code in (401, 403):
                    raise fail("forbidden", f"HTTP {r.status_code}")
                if r.status_code == 429:
                    raise fail("rate_limited", "HTTP 429")
                if not r.is_success:
                    raise fail("error", f"HTTP {r.status_code}")
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise fail("error", "feed over 2 MB")
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise fail("error", f"{type(exc).__name__}: {exc}") from exc

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        items: list[RawItem] = []
        errors: list[ConnectorError] = []
        for feed in self.feeds:
            try:
                items += parse_feed(feed, await self._get(feed))
            except ConnectorError as exc:
                errors.append(exc)
        self.failing = [e.health.message or e.health.state for e in errors]
        if errors and not items:
            raise errors[0]  # every feed failed: report it honestly
        return FetchResult(items=items)


def feeds_from_config(raw: dict[str, Any]) -> list[Feed]:
    out = []
    for f in raw.get("feeds", []) or []:
        if isinstance(f, dict) and f.get("url") and f.get("name"):
            out.append(Feed(str(f["name"]), str(f["url"])))
    return out
