"""Structured-output contracts for brain jobs.

The JSON schemas are hand-written in the strict subset both CLIs accept (every
property required, additionalProperties false, nullable via type unions). The
pydantic models validate whatever comes back.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

Priority = Literal["p0", "p1", "p2", "p3"]
CATEGORIES = [
    "request",
    "question",
    "fyi",
    "decision",
    "meeting",
    "review",
    "incident",
    "social",
    "other",
]

# The one handoff an item calls for: what the user's own coding agent could start on it
# when the user clicks (handoff.py). A model only ever picks from this list; the agent's
# instructions are fixed templates in code. The PR actions need a GitHub PR link on the
# item, or they're dropped.
HANDOFF_ACTIONS = ["none", "investigate", "draft_reply", "review_pr", "address_review", "fix_ci"]
HandoffAction = Literal[
    "none", "investigate", "draft_reply", "review_pr", "address_review", "fix_ci"
]


class ActionItem(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    due: date | None = None
    confidence: float = Field(ge=0, le=1)


class TriageEntry(BaseModel):
    item_id: int
    priority: Priority
    needs_reply: bool
    category: str
    summary: str = Field(max_length=200)  # prompt asks for <=140; allow slack, then trim
    action_items: list[ActionItem]
    reason: str = Field(max_length=160)
    action: HandoffAction = "none"


class TriageResult(BaseModel):
    items: list[TriageEntry]


class DigestBullet(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    item_ids: list[int]


class DigestResult(BaseModel):
    bullets: list[DigestBullet] = Field(min_length=1, max_length=8)


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


TRIAGE_SCHEMA: dict[str, Any] = _obj(
    {
        "items": {
            "type": "array",
            "items": _obj(
                {
                    "item_id": {"type": "integer"},
                    "priority": {"type": "string", "enum": ["p0", "p1", "p2", "p3"]},
                    "needs_reply": {"type": "boolean"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "summary": {"type": "string"},
                    "action_items": {
                        "type": "array",
                        "items": _obj(
                            {
                                "title": {"type": "string"},
                                "due": {"type": ["string", "null"]},
                                "confidence": {"type": "number"},
                            }
                        ),
                    },
                    "reason": {"type": "string"},
                    "action": {"type": "string", "enum": HANDOFF_ACTIONS},
                }
            ),
        },
    }
)

DIGEST_SCHEMA: dict[str, Any] = _obj(
    {
        "bullets": {
            "type": "array",
            "items": _obj(
                {
                    "text": {"type": "string"},
                    "item_ids": {"type": "array", "items": {"type": "integer"}},
                }
            ),
        },
    }
)

# ---------- agent collector: one tool-using run fetches new items and triages them ----------

ITEM_KINDS = ["dm", "mention", "chat", "email", "meeting", "announcement", "ticket", "other"]


class CollectedItem(BaseModel):
    external_id: str = Field(min_length=1)
    kind: Literal["dm", "mention", "chat", "email", "meeting", "announcement", "ticket", "other"]
    title: str
    body: str
    author: str | None
    url: str | None
    thread_id: str | None
    received_at: str
    priority: Priority
    needs_reply: bool
    category: str
    summary: str
    reason: str
    action_items: list[ActionItem]
    action: HandoffAction = "none"


class CollectedMe(BaseModel):
    """Who the person is on a source, for profile.md's Me section (profile.py checks it)."""

    name: str | None = None
    id: str | None = None
    email: str | None = None


class CollectedSource(BaseModel):
    source: str
    status: Literal["ok", "needs_auth", "error"]
    message: str | None
    items: list[CollectedItem]
    me: CollectedMe | None = None


class CollectResult(BaseModel):
    sources: list[CollectedSource]


COLLECT_SCHEMA: dict[str, Any] = _obj(
    {
        "sources": {
            "type": "array",
            "items": _obj(
                {
                    "source": {"type": "string"},
                    "status": {"type": "string", "enum": ["ok", "needs_auth", "error"]},
                    "message": {"type": ["string", "null"]},
                    "me": {
                        **_obj({k: {"type": ["string", "null"]} for k in ("name", "id", "email")}),
                        "type": ["object", "null"],
                    },
                    "items": {
                        "type": "array",
                        "items": _obj(
                            {
                                "external_id": {"type": "string"},
                                "kind": {"type": "string", "enum": ITEM_KINDS},
                                "title": {"type": "string"},
                                "body": {"type": "string"},
                                "author": {"type": ["string", "null"]},
                                "url": {"type": ["string", "null"]},
                                "thread_id": {"type": ["string", "null"]},
                                "received_at": {"type": "string"},
                                "priority": {"type": "string", "enum": ["p0", "p1", "p2", "p3"]},
                                "needs_reply": {"type": "boolean"},
                                "category": {"type": "string", "enum": CATEGORIES},
                                "summary": {"type": "string"},
                                "reason": {"type": "string"},
                                "action_items": TRIAGE_SCHEMA["properties"]["items"]["items"][
                                    "properties"
                                ]["action_items"],
                                "action": {"type": "string", "enum": HANDOFF_ACTIONS},
                            }
                        ),
                    },
                }
            ),
        },
    }
)

NEWS_TOPICS = [
    "agents",
    "evals",
    "security",
    "coding",
    "infra",
    "context",
    "models",
    "research",
    "case_study",
]


class NewsVerdict(BaseModel):
    id: int
    relevant: bool
    topic: Literal[
        "agents",
        "evals",
        "security",
        "coding",
        "infra",
        "context",
        "models",
        "research",
        "case_study",
    ]


class NewsResult(BaseModel):
    items: list[NewsVerdict]


NEWS_SCHEMA: dict[str, Any] = _obj(
    {
        "items": {
            "type": "array",
            "items": _obj(
                {
                    "id": {"type": "integer"},
                    "relevant": {"type": "boolean"},
                    "topic": {"type": "string", "enum": NEWS_TOPICS},
                }
            ),
        },
    }
)
