"""Fake News sources for --demo: canned feeds, no network. Links point at example.com."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from email.utils import format_datetime
from xml.sax.saxutils import escape

from .news import FetchError, NewsSource

# (source, hours ago, title, summary). The fake filter keeps the agent/eval/security ones.
_POSTS = [
    (
        "OpenAI",
        3,
        "Harness changes that moved our coding-agent evals",
        "Tool and context ablations.",
    ),
    ("OpenAI", 30, "A new office in Lisbon", "We are growing our team in Europe."),
    ("Anthropic", 6, "Containing agents: sandboxing lessons", "Egress proxies and permissions."),
    ("Anthropic", 52, "Measuring eval awareness in long-running agents", "Models notice tests."),
    ("LangChain", 9, "Building persistent agents with durable memory", "State outside context."),
    ("LangChain", 80, "Join us at our community meetup", "Pizza and talks."),
    ("Simon Willison", 20, "Prompt injection keeps finding new ways in", "Another trifecta."),
    ("METR", 100, "Benchmark noise: when a 3-point gap means something", "Paired comparisons."),
    ("Ramp Engineering", 140, "Shipping coding agents with verification gates", "Review and CI."),
    ("Ramp Engineering", 400, "An old post outside the seven-day window", "Never collected."),
]

DEMO_SOURCES = tuple(
    NewsSource(name, f"demo://{name.lower().replace(' ', '-')}")
    for name in dict.fromkeys(p[0] for p in _POSTS)
)


class DemoFetcher:
    def __init__(self, now: Callable[[], datetime]) -> None:
        self.now = now

    async def get(self, url: str, max_bytes: int, *, truncate: bool = False) -> bytes:
        src = next((s for s in DEMO_SOURCES if s.url == url), None)
        if src is None:
            raise FetchError("unknown demo source")
        items = "".join(
            f"<item><title>{escape(title)}</title>"
            f"<link>https://example.com/demo/{escape(src.url[7:])}/{i}</link>"
            f"<description>{escape(summary)}</description>"
            f"<pubDate>{format_datetime(self.now() - timedelta(hours=hours))}</pubDate></item>"
            for i, (name, hours, title, summary) in enumerate(_POSTS)
            if name == src.name
        )
        channel = f"<channel><title>{src.name}</title>{items}</channel>"
        return f"<rss version='2.0'>{channel}</rss>".encode()
