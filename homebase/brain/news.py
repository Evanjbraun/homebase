"""News filter: one cheap, zero-tool model call per batch keeps posts that match your interests.

Posts are public web content, but they are still wrapped as untrusted data (a title can
carry instructions) and redaction applies. Every call is metered like any AI run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from ..news import NewsService
from ..security import redact, wrap_untrusted
from .context import BrainContext, load_prompt
from .runner import run_structured
from .schemas import NEWS_SCHEMA, NewsResult

BATCH_SIZE = 40
MAX_BATCHES = 3  # per run; a first run collects about a week of posts


@dataclass
class NewsFilterOutcome:
    judged: int = 0
    kept: int = 0
    batches: int = 0


def render_posts(ctx: BrainContext, posts: list[dict[str, object]]) -> str:
    patterns = ctx.settings.get("ai.redact_patterns")
    blocks = []
    for p in posts:
        payload = {
            "source": p["source"],
            "title": redact(str(p.get("title") or ""), patterns),
            "summary": redact(str(p.get("snippet") or ""), patterns),
            "published": p.get("published_at"),
        }
        blocks.append(wrap_untrusted(int(str(p["id"])), json.dumps(payload, ensure_ascii=False)))
    return "\n".join(blocks)


async def run_news_filter(ctx: BrainContext, news: NewsService) -> NewsFilterOutcome:
    out = NewsFilterOutcome()
    interests = "\n".join(f"- {i}" for i in news.interests)
    today = datetime.now(UTC).date().isoformat()
    for _ in range(MAX_BATCHES):
        batch = news.pending(BATCH_SIZE)
        if not batch:
            break
        prompt = (
            f"INTERESTS (written by the user):\n{interests}\n\nToday is {today}.\n\n"
            f"POSTS ({len(batch)}):\n{render_posts(ctx, batch)}"
        )
        result = await run_structured(
            ctx.provider,
            system=load_prompt("news"),
            prompt=prompt,
            schema=NEWS_SCHEMA,
            model_cls=NewsResult,
            model=ctx.model,
            effort=ctx.effort,
            timeout_s=ctx.timeout_s,
            on_usage=ctx.record,
        )
        ids = [int(p["id"]) for p in batch]
        verdicts = {v.id: (v.relevant, v.topic) for v in result.items if v.id in set(ids)}
        kept, judged = news.apply_verdicts(ids, verdicts)
        out.kept += kept
        out.judged += judged
        out.batches += 1
    return out
