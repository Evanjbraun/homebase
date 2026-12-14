"""Everything a brain job needs, bundled so triage/digest stay easy to test."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from typing import Any

from ..analytics.collector import record_usage
from ..analytics.pricing import Pricing
from ..security import redact, wrap_untrusted
from ..settings import RuntimeSettings, ai_allowed_for_source
from .providers.base import Provider, Usage

PROMPT_BODY_CHARS = 1500


def load_prompt(name: str) -> str:
    return resources.files("homebase.brain.prompts").joinpath(f"{name}.md").read_text("utf-8")


@dataclass
class BrainContext:
    conn: sqlite3.Connection
    settings: RuntimeSettings
    provider: Provider
    model: str | None
    profile: str
    feature: str
    job_run_id: int | None = None
    usage: list[Usage] = field(default_factory=list)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    pricing: Pricing | None = None
    effort: str | None = None  # CLI effort level; None = the CLI's default

    @property
    def timeout_s(self) -> float:
        return float(self.settings.get("ai.timeout_s"))

    def record(self, usage: Usage, model: str | None) -> None:
        self.usage.append(usage)
        record_usage(
            self.conn,
            usage,
            origin="homebase",
            feature=self.feature,
            provider=self.provider.id,
            model=model or self.model,
            job_run_id=self.job_run_id,
            at=self.clock().astimezone(UTC).isoformat(timespec="seconds"),
            pricing=self.pricing,
        )

    def ai_allowed(self, source: str) -> bool:
        return ai_allowed_for_source(self.settings, source)

    def render_items(self, items: list[dict[str, Any]], extra: tuple[str, ...] = ()) -> str:
        patterns = self.settings.get("ai.redact_patterns")
        blocks = []
        for it in items:
            payload = {
                "source": it["source"],
                "kind": it["kind"],
                "author": it.get("author"),
                "title": redact(it.get("title") or "", patterns),
                "body": redact((it.get("body") or "")[:PROMPT_BODY_CHARS], patterns),
                "received_at": it["received_at"],
            }
            for key in extra:
                payload[key] = it.get(key)
            blocks.append(wrap_untrusted(it["id"], json.dumps(payload, ensure_ascii=False)))
        return "\n".join(blocks)
