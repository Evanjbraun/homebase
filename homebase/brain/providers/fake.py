"""Deterministic provider for tests and --demo. Reads the items out of the prompt."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..schemas import NEWS_SCHEMA, TRIAGE_SCHEMA
from .base import (
    AgentRun,
    ProviderError,
    ProviderResult,
    ProviderStatus,
    ToolCall,
    estimate_usage,
)

_SOURCE_RE = re.compile(r"^- source: (\S+)$", re.M)
_ITEM_RE = re.compile(r'<untrusted_item id="(\d+)">(.*?)</untrusted_item>', re.S)
_URGENT = ("eod", "today", "asap", "urgent", "before 3", "failing", "outage")
_SOON = ("by friday", "tomorrow", "need", "approval", "sign-off", "review", "confirm")
_PROBLEM = ("why", "outage", "incident", "error", "latency", "lost", "broken", "paged")
# Demo News filter: keyword rules, first match sets the topic.
_NEWS_TOPICS = [
    ("security", ("injection", "sandbox", "contain", "trifecta", "guardrail")),
    ("evals", ("eval", "benchmark", "noise", "measur")),
    ("coding", ("coding", "code review", "verification", "ci")),
    ("agents", ("agent", "harness", "tool", "mcp")),
    ("context", ("memory", "context", "retriev")),
]


def _items(prompt: str) -> list[tuple[int, dict[str, Any]]]:
    out = []
    for m in _ITEM_RE.finditer(prompt):
        try:
            out.append((int(m.group(1)), json.loads(m.group(2))))
        except ValueError:
            continue
    return out


def _triage(item_id: int, it: dict[str, Any]) -> dict[str, Any]:
    text = f"{it.get('title', '')} {it.get('body', '')}".lower()
    kind, author = it.get("kind", ""), it.get("author") or "someone"
    if kind == "announcement":
        priority = "p3"
    elif any(w in text for w in _URGENT):
        priority = "p0" if kind in ("pr_ci", "mention") else "p1"
    elif any(w in text for w in _SOON):
        priority = "p1" if kind in ("email", "pr_review") else "p2"
    else:
        priority = "p2" if kind != "meeting" else "p3"
    needs_reply = kind in ("dm", "mention", "chat", "email") and (
        "?" in text or any(w in text for w in _SOON + _URGENT)
    )
    title = it.get("title", "")
    actions: list[dict[str, Any]] = []
    if kind == "pr_review":
        actions.append(
            {"title": f"Review {title.split(': ', 1)[-1]}", "due": None, "confidence": 0.8}
        )
    elif kind == "pr_ci":
        actions.append(
            {
                "title": f"Fix failing checks: {title.split(': ', 1)[-1]}",
                "due": None,
                "confidence": 0.85,
            }
        )
    elif needs_reply and priority in ("p0", "p1"):
        due = None
        if "friday" in text:
            today = datetime.now(UTC).date()
            due = (today + timedelta(days=(4 - today.weekday()) % 7)).isoformat()
        actions.append({"title": f"Reply to {author}: {title[:80]}", "due": due, "confidence": 0.7})
    action = "none"  # the handoff a demo item offers (handoff.py)
    if needs_reply and any(w in text for w in _PROBLEM):
        action = "investigate"
    elif needs_reply and priority in ("p0", "p1"):
        action = "draft_reply"
    category = {
        "pr_review": "review",
        "pr_ci": "incident",
        "announcement": "fyi",
        "meeting": "meeting",
    }.get(kind, "request" if needs_reply else "fyi")
    return {
        "item_id": item_id,
        "priority": priority,
        "needs_reply": needs_reply,
        "category": category,
        "summary": f"{author}: {title}"[:140],
        "action_items": actions,
        "reason": f"demo rule for {kind}"[:100],
        "action": action,
    }


def _news(item_id: int, it: dict[str, Any]) -> dict[str, Any]:
    text = f"{it.get('title', '')} {it.get('summary', '')}".lower()
    words = set(re.findall(r"[a-z]+", text))
    for topic, keys in _NEWS_TOPICS:
        if any((k in words) if len(k) <= 3 else (k in text) for k in keys):
            return {"id": item_id, "relevant": True, "topic": topic}
    return {"id": item_id, "relevant": False, "topic": "research"}


def _digest(items: list[tuple[int, dict[str, Any]]]) -> dict[str, Any]:
    rank = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}
    scored = sorted(items, key=lambda p: rank.get(p[1].get("priority") or "p2", 2))
    bullets = [
        {"text": f"{it.get('summary') or it.get('title')}", "item_ids": [iid]}
        for iid, it in scored[:6]
    ]
    return {
        "bullets": bullets or [{"text": "Nothing needs your attention right now.", "item_ids": []}]
    }


class FakeProvider:
    id = "fake"

    def __init__(
        self,
        *,
        fail_with: ProviderError | None = None,
        bad_first_output: bool = False,
        agent_output: Any = None,
        agent_calls: list[ToolCall] | None = None,
    ) -> None:
        self.calls = 0
        self._fail_with = fail_with
        self._bad_first = bad_first_output
        # Collector runs: a dict, or a callable(prompt) -> dict. Default: every source ok, empty.
        self.agent_output = agent_output
        self.agent_calls = agent_calls or []
        self.agent_requests: list[dict[str, Any]] = []
        self.efforts: list[str | None] = []

    async def available(self) -> ProviderStatus:
        return ProviderStatus(self.id, True, "fake", message="Deterministic demo provider")

    async def run(
        self,
        prompt: str,
        *,
        system: str,
        schema: dict[str, Any] | None,
        model: str | None,
        timeout_s: float,
        effort: str | None = None,
    ) -> ProviderResult:
        self.calls += 1
        self.efforts.append(effort)
        if self._fail_with:
            raise self._fail_with
        items = _items(prompt)
        if self._bad_first and self.calls == 1:
            parsed: Any = {"items": [{"item_id": "not-an-int"}]}
        elif schema is TRIAGE_SCHEMA:
            parsed = {"items": [_triage(i, it) for i, it in items]}
        elif schema is NEWS_SCHEMA:
            parsed = {"items": [_news(i, it) for i, it in items]}
        else:
            parsed = _digest(items)
        text = json.dumps(parsed)
        usage = estimate_usage(system + prompt, text)
        usage.duration_ms = 5
        return ProviderResult(text, parsed, usage, model or "fake", raw=None)

    async def run_agent(
        self,
        prompt: str,
        *,
        system: str,
        schema: dict[str, Any] | None,
        model: str | None,
        timeout_s: float,
        allowed_tools: list[str],
        mcp_config: str | None = None,
        max_usd: float | None = None,
        effort: str | None = None,
        env: dict[str, str] | None = None,
        mcp_servers: dict[str, dict[str, Any]] | None = None,
    ) -> AgentRun:
        self.calls += 1
        self.agent_requests.append(
            {
                "prompt": prompt,
                "system": system,
                "schema": schema,
                "allowed_tools": list(allowed_tools),
                "mcp_config": mcp_config,
                "mcp_servers": mcp_servers,
                "env": env,
                "model": model,
                "effort": effort,
            }
        )
        if self._fail_with:
            raise self._fail_with
        out = self.agent_output
        if callable(out):
            out = out(prompt)
        if out is None:
            names = _SOURCE_RE.findall(prompt)
            out = {
                "sources": [
                    {"source": n, "status": "ok", "message": None, "items": []} for n in names
                ]
            }
        text = json.dumps(out)
        usage = estimate_usage(system + prompt, text)
        usage.duration_ms = 5
        return AgentRun(
            ProviderResult(text, out, usage, model or "fake", raw=None),
            calls=list(self.agent_calls),
            available_tools=list(allowed_tools),
        )
