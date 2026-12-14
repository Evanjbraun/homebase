"""Connector protocol and the normalized item shape (spec section 6)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

HealthState = Literal[
    "ok", "needs_auth", "needs_admin_consent", "forbidden", "rate_limited", "error", "unknown"
]

BODY_MAX_CHARS = 4000


@dataclass(frozen=True)
class ConnectorHealth:
    state: HealthState
    message: str | None = None


@dataclass
class RawItem:
    source: str
    kind: str
    external_id: str
    title: str
    received_at: datetime
    body: str = ""
    author: str | None = None
    thread_id: str | None = None
    url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.body = self.body[:BODY_MAX_CHARS]

    @property
    def content_hash(self) -> str:
        payload = json.dumps([self.title, self.body, self.author, self.url], sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:32]


@dataclass
class FetchResult:
    items: list[RawItem]
    cursor: str | None = None
    # Kinds for which `items` is the complete current set (e.g. open review requests).
    # Stored items of these kinds (from this connector's source) that are missing
    # were resolved upstream and leave the screen; they come back if they reappear.
    complete_kinds: set[str] = field(default_factory=set)


class ConnectorError(Exception):
    """A fetch failure with an honest health state (needs_auth, rate_limited, ...)."""

    def __init__(self, health: ConnectorHealth) -> None:
        super().__init__(health.message or health.state)
        self.health = health


class Connector(Protocol):
    id: str
    kinds: set[str]

    async def health(self) -> ConnectorHealth: ...

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult: ...
