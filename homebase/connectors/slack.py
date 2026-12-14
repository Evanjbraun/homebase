"""Slack connector: DMs and group DMs, @mentions, and announcement channels.

Uses a Slack *user* token (xoxp-...) from an app the user creates; see
docs/slack-setup.md. The token lives only in the OS keyring. Read-only.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ..keystore import get_secret
from .base import ConnectorError, ConnectorHealth, FetchResult, RawItem

TOKEN_SECRET = "slack_user_token"
API = "https://slack.com/api/"
TIMEOUT_S = 30
DM_LOOKBACK_DAYS = 3
ANNOUNCE_LOOKBACK_DAYS = 7
MENTION_LOOKBACK_DAYS = 7
MAX_CONVERSATIONS = 40
MAX_MESSAGES = 50
MAX_CHANNEL_PAGES = 10
SKIP_SUBTYPES = {
    "channel_join",
    "channel_leave",
    "message_deleted",
    "channel_topic",
    "channel_purpose",
    "group_join",
    "group_leave",
}
AUTH_ERRORS = {
    "invalid_auth",
    "not_authed",
    "token_revoked",
    "token_expired",
    "account_inactive",
    "no_permission",
}


def health_for_error(error: str, payload: dict[str, Any] | None = None) -> ConnectorHealth:
    payload = payload or {}
    if error in AUTH_ERRORS:
        return ConnectorHealth("needs_auth", f"Slack: {error}")
    if error == "missing_scope":
        return ConnectorHealth(
            "forbidden", f"Slack: missing scope {payload.get('needed', '')}".strip()
        )
    if error in ("ratelimited", "rate_limited"):
        return ConnectorHealth("rate_limited", "Slack rate limit hit")
    if error in ("team_access_not_granted", "ekm_access_denied", "access_denied"):
        return ConnectorHealth(
            "needs_admin_consent",
            f"Slack: {error} (a workspace admin may need to approve the app)",
        )
    return ConnectorHealth("error", f"Slack: {error}")


class SlackClient:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=API,
            timeout=TIMEOUT_S,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        # Form-encoded POST: every method we use accepts it, and some (auth.test) are
        # documented as POST-only.
        r = await self._client.post(
            method, data={k: str(v) for k, v in params.items() if v is not None}
        )
        if r.status_code == 429:
            raise ConnectorError(
                ConnectorHealth(
                    "rate_limited",
                    f"Slack rate limit; retry after {r.headers.get('Retry-After', '?')}s",
                )
            )
        if not r.is_success:
            raise ConnectorError(ConnectorHealth("error", f"Slack HTTP {r.status_code}"))
        data: dict[str, Any] = r.json()
        if not data.get("ok"):
            raise ConnectorError(health_for_error(str(data.get("error", "unknown")), data))
        return data


# ---------------------------------------------------------------- text


_USER_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|([^>]+))?>")
_CHANNEL_RE = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]*))?>")
_SPECIAL_RE = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")
_SUBTEAM_RE = re.compile(r"<!subteam\^[A-Z0-9]+(?:\|([^>]+))?>")
_LINK_RE = re.compile(r"<((?:https?|mailto):[^|>]+)(?:\|([^>]+))?>")


def clean_mrkdwn(text: str, names: dict[str, str]) -> str:
    text = _USER_RE.sub(lambda m: "@" + (names.get(m.group(1)) or m.group(2) or m.group(1)), text)
    text = _CHANNEL_RE.sub(lambda m: "#" + (m.group(2) or m.group(1)), text)
    text = _SPECIAL_RE.sub(lambda m: "@" + m.group(1), text)
    text = _SUBTEAM_RE.sub(lambda m: m.group(1) or "@team", text)
    text = _LINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
    return html.unescape(text).strip()


def first_line(text: str, limit: int = 140) -> str:
    line = text.strip().splitlines()[0] if text.strip() else "(no text)"
    return line if len(line) <= limit else line[: limit - 1] + "…"


def ts_to_dt(ts: str) -> datetime:
    return datetime.fromtimestamp(float(ts), UTC)


def _updated_seconds(ch: dict[str, Any]) -> float | None:
    """conversations.list `updated` (unit not documented consistently: ms or s)."""
    v = ch.get("updated")
    if not isinstance(v, int | float) or v <= 0:
        return None
    return v / 1000 if v > 1e11 else float(v)


def permalink(workspace_url: str, channel: str, ts: str) -> str:
    return f"{workspace_url.rstrip('/')}/archives/{channel}/p{ts.replace('.', '')}"


# ---------------------------------------------------------------- connector


class SlackConnector:
    id = "slack"
    kinds = {"dm", "mention", "announcement"}

    def __init__(
        self,
        client: SlackClient | None = None,
        *,
        announcement_channels: list[str] | None = None,
        now: Any = None,
    ) -> None:
        self._client = client
        self._announce = [c.strip() for c in (announcement_channels or []) if c.strip()]
        self._names: dict[str, str] = {}
        self._channel_ids: dict[str, str] = {}
        self._me: dict[str, Any] | None = None
        self._now = now or (lambda: datetime.now(UTC))

    def _c(self) -> SlackClient:
        if self._client is not None:
            return self._client
        token = get_secret(TOKEN_SECRET)
        if not token:
            raise ConnectorError(
                ConnectorHealth("needs_auth", "Add a Slack user token (see docs/slack-setup.md)")
            )
        self._client = SlackClient(token)
        return self._client

    async def health(self) -> ConnectorHealth:
        try:
            me = await self._c().call("auth.test")
        except ConnectorError as exc:
            return exc.health
        except httpx.HTTPError as exc:
            return ConnectorHealth("error", f"{type(exc).__name__}: {exc}")
        self._me = me
        return ConnectorHealth("ok", f"{me.get('team')} as {me.get('user')}")

    async def _name(self, user_id: str | None) -> str | None:
        if not user_id:
            return None
        if user_id not in self._names:
            try:
                u = (await self._c().call("users.info", user=user_id))["user"]
                p = u.get("profile") or {}
                self._names[user_id] = (
                    p.get("display_name")
                    or p.get("real_name")
                    or u.get("real_name")
                    or u.get("name")
                    or user_id
                )
            except ConnectorError:
                self._names[user_id] = user_id
        return self._names[user_id]

    async def _clean(self, text: str) -> str:
        for uid in set(_USER_RE.findall(text)):
            await self._name(uid[0])
        return clean_mrkdwn(text, self._names)

    async def _message_item(
        self,
        kind: str,
        channel: str,
        msg: dict[str, Any],
        label: str | None = None,
        url: str | None = None,
    ) -> RawItem:
        assert self._me is not None
        text = await self._clean(msg.get("text") or "")
        author = await self._name(msg.get("user")) or msg.get("username") or label
        ts = msg["ts"]
        return RawItem(
            source="slack",
            kind=kind,
            external_id=f"{channel}:{ts}",
            thread_id=f"{channel}:{msg.get('thread_ts') or ts}",
            author=author,
            title=first_line(text)
            if kind != "announcement" or not label
            else f"{label}: {first_line(text, 120)}",
            body=text,
            url=url or permalink(self._me.get("url", ""), channel, ts),
            received_at=ts_to_dt(ts),
            raw={"channel": channel, "ts": ts, "thread_ts": msg.get("thread_ts")},
        )

    def _skip(self, msg: dict[str, Any]) -> bool:
        assert self._me is not None
        return (
            msg.get("subtype") in SKIP_SUBTYPES
            or msg.get("user") == self._me["user_id"]
            or not msg.get("ts")
        )

    async def _list_conversations(self, types: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor = None
        for _ in range(MAX_CHANNEL_PAGES):
            data = await self._c().call(
                "conversations.list", types=types, limit=200, exclude_archived="true", cursor=cursor
            )
            out += data.get("channels") or []
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return out

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        c = self._c()
        if self._me is None:
            self._me = await c.call("auth.test")
        state: dict[str, Any] = json.loads(cursor) if cursor else {}
        seen_ts: dict[str, str] = state.get("seen", {})
        now = self._now()
        items: list[RawItem] = []
        ids: set[str] = set()

        def add(item: RawItem) -> None:
            if item.external_id not in ids:
                ids.add(item.external_id)
                items.append(item)

        # DMs and group DMs, incremental per conversation. conversations.list has no
        # activity ordering, and 1:1 IM objects carry no `updated` field (only MPIMs do),
        # so pick a bounded set each sync: conversations with recent known activity
        # first, then MPIMs updated recently, then the rest in round-robin order, so
        # every DM gets checked within a few syncs without blowing the rate limit.
        dm_floor = f"{(now - timedelta(days=DM_LOOKBACK_DAYS)).timestamp():.6f}"
        convs = [
            ch
            for ch in await self._list_conversations("im,mpim")
            if not ch.get("is_user_deleted") and not ch.get("is_archived")
        ]
        floor_f = float(dm_floor)
        active = sorted(
            (ch for ch in convs if float(seen_ts.get(ch["id"], 0)) >= floor_f),
            key=lambda ch: -float(seen_ts[ch["id"]]),
        )
        fresh = [ch for ch in convs if ch not in active and (_updated_seconds(ch) or 0) >= floor_f]
        rest = sorted(
            (ch for ch in convs if ch not in active and ch not in fresh), key=lambda ch: ch["id"]
        )
        budget = max(0, MAX_CONVERSATIONS - len(active) - len(fresh))
        start = int(state.get("rr", 0)) % len(rest) if rest else 0
        rotated = (rest[start:] + rest[:start])[:budget]
        state["rr"] = start + len(rotated)
        for ch in (active + fresh)[:MAX_CONVERSATIONS] + rotated:
            oldest = max(seen_ts.get(ch["id"], dm_floor), dm_floor, key=float)
            if (updated := _updated_seconds(ch)) is not None and updated <= float(oldest):
                continue  # nothing new since last sync; saves a call
            hist = await c.call(
                "conversations.history", channel=ch["id"], oldest=oldest, limit=MAX_MESSAGES
            )
            msgs = hist.get("messages") or []
            for m in msgs:
                if not self._skip(m):
                    add(await self._message_item("dm", ch["id"], m))
            if msgs:
                seen_ts[ch["id"]] = max((m["ts"] for m in msgs if m.get("ts")), key=float)

        # Announcement channels.
        if self._announce:
            if not self._channel_ids:
                for ch in await self._list_conversations("public_channel,private_channel"):
                    self._channel_ids[ch["name"]] = ch["id"]
            ann_floor = f"{(now - timedelta(days=ANNOUNCE_LOOKBACK_DAYS)).timestamp():.6f}"
            for ref in self._announce:
                name = ref.lstrip("#")
                cid = ref if re.fullmatch(r"[CG][A-Z0-9]+", ref) else self._channel_ids.get(name)
                if not cid:
                    continue  # unknown or not a member; shown via doctor later
                oldest = max(seen_ts.get(cid, ann_floor), ann_floor, key=float)
                hist = await c.call(
                    "conversations.history", channel=cid, oldest=oldest, limit=MAX_MESSAGES
                )
                msgs = [
                    m
                    for m in hist.get("messages") or []
                    if m.get("ts") and m.get("subtype") not in SKIP_SUBTYPES
                ]
                for m in msgs:
                    add(await self._message_item("announcement", cid, m, label=f"#{name}"))
                if msgs:
                    seen_ts[cid] = max((m["ts"] for m in msgs), key=float)

        # @mentions anywhere (search API). Already-seen messages are deduped by id.
        after = (now - timedelta(days=MENTION_LOOKBACK_DAYS + 1)).date().isoformat()
        found = await c.call(
            "search.messages",
            query=f"<@{self._me['user_id']}> after:{after}",
            sort="timestamp",
            sort_dir="desc",
            count=MAX_MESSAGES,
        )
        for m in (found.get("messages") or {}).get("matches") or []:
            channel = (m.get("channel") or {}).get("id")
            if not channel or not m.get("ts") or m.get("user") == self._me["user_id"]:
                continue
            add(await self._message_item("mention", channel, m, url=m.get("permalink")))

        return FetchResult(
            items=items, cursor=json.dumps({"seen": seen_ts, "rr": state.get("rr", 0)})
        )
