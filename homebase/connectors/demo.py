"""Fake connector producing realistic items of every kind. Used by --demo and tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .base import ConnectorHealth, FetchResult, RawItem

# (source, kind, author, title, body, minutes_ago_or_ahead, url)
_SEED: list[tuple[str, str, str, str, str, int, str]] = [
    (
        "slack",
        "dm",
        "Priya Shah",
        "Can you review the Q1 roadmap draft before 3?",
        "Hey, I dropped the Q1 roadmap draft in the team folder. Could you look before "
        "the 3pm sync? Mostly need eyes on the staffing section.",
        -12,
        "slack://dm/priya",
    ),
    (
        "slack",
        "dm",
        "Marcus Lee",
        "lunch tomorrow?",
        "Free for lunch tomorrow? Want to pick your brain on the migration.",
        -95,
        "slack://dm/marcus",
    ),
    (
        "slack",
        "mention",
        "Dana Ortiz",
        "@you can you confirm the rollout date in #launch?",
        "We need a final yes/no on the Dec 15 rollout by EOD.",
        -40,
        "slack://channel/launch",
    ),
    (
        "teams",
        "chat",
        "Alex Kim",
        "Budget sheet is updated",
        "Updated the budget sheet with vendor quotes. Two line items need your sign-off.",
        -180,
        "msteams://chat/alex",
    ),
    (
        "outlook",
        "email",
        "Jordan Patel",
        "Contract renewal: action needed by Friday",
        "Legal needs your approval on the renewal terms. Redlines attached.",
        -300,
        "ms-outlook://mail/renewal",
    ),
    (
        "slack",
        "announcement",
        "#announcements",
        "Office closed Dec 24-26",
        "All offices will be closed Dec 24 through Dec 26. Enjoy the break!",
        -600,
        "slack://channel/announcements",
    ),
    (
        "outlook",
        "announcement",
        "All Company",
        "Q4 all-hands recording is up",
        "The recording and slides from Thursday's all-hands are now on the intranet.",
        -1440,
        "ms-outlook://mail/allhands",
    ),
    (
        "rss",
        "announcement",
        "Status page",
        "Resolved: elevated API latency",
        "Latency on the public API returned to normal at 09:42 UTC.",
        -200,
        "https://status.example.com/incidents/1",
    ),
    (
        "outlook",
        "meeting",
        "Calendar",
        "Q1 roadmap sync",
        "Attendees: Priya Shah, Dana Ortiz, you. Join: Teams link.",
        45,
        "https://teams.example.com/meet/roadmap",
    ),
    (
        "outlook",
        "meeting",
        "Calendar",
        "1:1 with manager",
        "Weekly 1:1.",
        180,
        "https://teams.example.com/meet/1on1",
    ),
    (
        "github",
        "pr_review",
        "octo-dev",
        "Review requested: acme/api#482 Add rate limiter",
        "Adds a token-bucket rate limiter to the public API gateway.",
        -70,
        "https://github.com/acme/api/pull/482",
    ),
    (
        "github",
        "pr_changes",
        "jlin",
        "Changes requested: acme/web#1302 Cache the session lookup",
        "Nice speedup. Two things before this can go in: give the cache a TTL (sessions can be"
        " revoked), and add a test for the expired-session case.",
        -35,
        "https://github.com/acme/web/pull/1302",
    ),
    (
        "github",
        "pr_ci",
        "ci",
        "Checks failing: acme/web#1290 Migrate to new auth client",
        "2 of 14 checks failed: e2e-chrome, lint.",
        -25,
        "https://github.com/acme/web/pull/1290",
    ),
    (
        "github",
        "mention",
        "sam-r",
        "@you mentioned in acme/infra#77",
        "Do you know why the staging deploy role lost s3:PutObject?",
        -150,
        "https://github.com/acme/infra/issues/77",
    ),
]


class DemoConnector:
    id = "demo"
    kinds = {
        "dm",
        "mention",
        "chat",
        "email",
        "announcement",
        "meeting",
        "pr_review",
        "pr_changes",
        "pr_ci",
    }

    def __init__(self, now: datetime | None = None) -> None:
        self._now = now

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth("ok", "Demo data (no real accounts)")

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        now = self._now or datetime.now(UTC)
        items = [
            RawItem(
                source=source,
                kind=kind,
                external_id=f"demo-{i}",
                thread_id=f"demo-thread-{i}",
                author=author,
                title=title,
                body=body,
                url=url,
                received_at=now + timedelta(minutes=offset),
                raw={"demo": True},
            )
            for i, (source, kind, author, title, body, offset, url) in enumerate(_SEED)
        ]
        return FetchResult(items=items, cursor=None)
