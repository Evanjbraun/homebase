"""Microsoft Graph connector: unread Outlook mail, Teams 1:1/group chats, next-24h calendar.

Auth is MSAL device-code flow against the user's own public-client app registration
(see docs/msgraph-setup.md). Delegated, read-only scopes. When a tenant blocks consent,
the exact Graph/AAD error is shown as needs_admin_consent; nothing fails silently.

Token cache: MSAL's cache is larger than Windows Credential Manager allows per entry,
so it is Fernet-encrypted on disk and only the 44-byte key lives in the OS keyring.
"""

from __future__ import annotations

import asyncio
import html
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

from ..keystore import get_secret, set_secret
from .base import ConnectorError, ConnectorHealth, FetchResult, RawItem

GRAPH = "https://graph.microsoft.com/v1.0/"
# offline_access/openid/profile are added by MSAL itself (it rejects them if passed).
SCOPES = ["User.Read", "Mail.Read", "Chat.Read", "Calendars.Read"]
MAIL_SCOPES = ["User.Read", "Mail.Read"]
CACHE_KEY_SECRET = "msgraph_cache_key"
TIMEOUT_S = 30
MAIL_LOOKBACK_DAYS = 7
CHAT_LOOKBACK_DAYS = 3
CALENDAR_HOURS = 24
MAX_MAIL = 50
MAX_CHATS = 50
GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CONSENT_CODES = ("AADSTS65001", "AADSTS90094", "AADSTS90095", "AADSTS65004", "consent_required")


def health_for_graph(status: int, body: dict[str, Any] | str) -> ConnectorHealth:
    err = body.get("error", {}) if isinstance(body, dict) else {}
    code = err.get("code", "") if isinstance(err, dict) else ""
    msg = (err.get("message", "") if isinstance(err, dict) else "") or str(body)[:300]
    text = f"Graph {status} {code}: {msg}".strip()
    if status == 401 or code == "InvalidAuthenticationToken":
        return ConnectorHealth("needs_auth", text)
    if status == 429:
        return ConnectorHealth("rate_limited", text)
    if status == 403 and (
        code in ("Authorization_RequestDenied", "Forbidden", "ErrorAccessDenied")
        or "consent" in msg.lower()
    ):
        return ConnectorHealth("needs_admin_consent", text)
    if status == 403:
        return ConnectorHealth("forbidden", text)
    return ConnectorHealth("error", text)


def health_for_msal(result: dict[str, Any]) -> ConnectorHealth:
    desc = str(result.get("error_description") or result.get("error") or "sign-in failed")
    if any(c in desc for c in CONSENT_CODES):
        return ConnectorHealth("needs_admin_consent", desc.splitlines()[0][:400])
    return ConnectorHealth("needs_auth", desc.splitlines()[0][:400])


# ---------------------------------------------------------------- auth


class GraphAuth(Protocol):
    async def token(self) -> str: ...


class EncryptedFileCache:
    """MSAL SerializableTokenCache persisted as a Fernet-encrypted file."""

    def __init__(self, path: Path) -> None:
        import msal

        self.path = path
        self.cache = msal.SerializableTokenCache()
        self._lock = threading.Lock()
        if path.exists():
            try:
                self.cache.deserialize(self._fernet().decrypt(path.read_bytes()).decode())
            except Exception:
                path.unlink(missing_ok=True)  # key lost or file corrupt: sign in again

    def _fernet(self) -> Any:
        from cryptography.fernet import Fernet

        key = get_secret(CACHE_KEY_SECRET)
        if not key:
            key = Fernet.generate_key().decode()
            set_secret(CACHE_KEY_SECRET, key)
        return Fernet(key.encode())

    def save(self) -> None:
        with self._lock:
            if self.cache.has_state_changed:
                self.path.write_bytes(self._fernet().encrypt(self.cache.serialize().encode()))
                self.cache.has_state_changed = False

    def clear(self) -> None:
        import msal

        with self._lock:
            self.cache = msal.SerializableTokenCache()
            self.path.unlink(missing_ok=True)


@dataclass
class DeviceLogin:
    status: str = "idle"  # idle | pending | done | error
    user_code: str | None = None
    verification_uri: str | None = None
    expires_at: str | None = None
    message: str | None = None
    account: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            k: getattr(self, k)
            for k in ("status", "user_code", "verification_uri", "expires_at", "message", "account")
        }


class MsalAuth:
    def __init__(
        self, client_id: str, tenant: str, cache_path: Path, *, email_only: bool = False
    ) -> None:
        self.client_id, self.tenant = client_id, tenant or "organizations"
        self._cache_path = cache_path
        self._store: EncryptedFileCache | None = None
        self._app: Any = None
        self.login = DeviceLogin()
        self.scopes = MAIL_SCOPES if email_only else SCOPES

    def _ensure(self) -> Any:
        if not GUID_RE.match(self.client_id or ""):
            raise ConnectorError(
                ConnectorHealth(
                    "needs_auth",
                    "Set your app registration's client ID (see docs/msgraph-setup.md)",
                )
            )
        if self._app is None:
            import msal

            self._store = EncryptedFileCache(self._cache_path)
            self._app = msal.PublicClientApplication(
                self.client_id,
                authority=f"https://login.microsoftonline.com/{self.tenant}",
                token_cache=self._store.cache,
            )
        return self._app

    def account_name(self) -> str | None:
        try:
            accounts = self._ensure().get_accounts()
        except ConnectorError:
            return None
        return accounts[0].get("username") if accounts else None

    async def token(self) -> str:
        app = self._ensure()
        accounts = app.get_accounts()
        if not accounts:
            raise ConnectorError(
                ConnectorHealth(
                    "needs_auth",
                    "Not signed in to Microsoft 365: use Sign in on the Connectors page",
                )
            )
        result = await asyncio.to_thread(app.acquire_token_silent, self.scopes, account=accounts[0])
        assert self._store is not None
        self._store.save()
        if not result or "access_token" not in result:
            raise ConnectorError(health_for_msal(result or {"error": "session expired; sign in"}))
        return str(result["access_token"])

    async def start_device_login(self, on_done: Any) -> DeviceLogin:
        """Begin device-code sign-in; MSAL polls in a worker thread until done or expired."""
        app = self._ensure()
        if self.login.status == "pending":
            return self.login
        flow = await asyncio.to_thread(app.initiate_device_flow, scopes=self.scopes)
        if "user_code" not in flow:
            self.login = DeviceLogin(status="error", message=health_for_msal(flow).message)
            return self.login
        expires = datetime.now(UTC) + timedelta(seconds=int(flow.get("expires_in", 900)))
        self.login = DeviceLogin(
            status="pending",
            user_code=flow["user_code"],
            verification_uri=flow.get("verification_uri"),
            expires_at=expires.isoformat(timespec="seconds"),
            message=flow.get("message"),
        )

        async def wait() -> None:
            result = await asyncio.to_thread(app.acquire_token_by_device_flow, flow)
            assert self._store is not None
            self._store.save()
            if "access_token" in result:
                claims = result.get("id_token_claims") or {}
                self.login = DeviceLogin(status="done", account=claims.get("preferred_username"))
            else:
                self.login = DeviceLogin(status="error", message=health_for_msal(result).message)
            await on_done()

        self.login.task = asyncio.create_task(wait())
        return self.login

    def sign_out(self) -> None:
        if self._store is not None:
            self._store.clear()
        self._app = None
        self.login = DeviceLogin()


# ---------------------------------------------------------------- parsing


_TAG_RE = re.compile(r"<[^>]+>")


def html_to_text(s: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>", "\n", s or "")
    return re.sub(r"[ \t]+", " ", html.unescape(_TAG_RE.sub("", s))).strip()


def _dt(s: str | None) -> datetime:
    if not s:
        return datetime.now(UTC)
    s = s.replace("Z", "+00:00")
    if "." in s:  # Graph sends 7 fractional digits; Python wants at most 6
        head, _, tail = s.partition(".")
        frac = re.match(r"\d+", tail)
        rest = tail[frac.end() :] if frac else tail
        s = f"{head}.{(frac.group(0) if frac else '0')[:6]}{rest}"
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def parse_mail(
    messages: list[dict[str, Any]], announcement_senders: set[str], focused_only: bool
) -> list[RawItem]:
    items = []
    for m in messages:
        sender = (m.get("from") or {}).get("emailAddress") or {}
        address = (sender.get("address") or "").lower()
        is_announcement = address in announcement_senders
        if (
            focused_only
            and not is_announcement
            and m.get("inferenceClassification", "focused") == "other"
        ):
            continue
        items.append(
            RawItem(
                source="outlook",
                kind="announcement" if is_announcement else "email",
                external_id=f"mail:{m['id']}",
                thread_id=f"mail:{m.get('conversationId') or m['id']}",
                author=sender.get("name") or address or None,
                title=m.get("subject") or "(no subject)",
                body=m.get("bodyPreview") or "",
                url=m.get("webLink"),
                received_at=_dt(m.get("receivedDateTime")),
                raw={
                    "email": {
                        "important": (
                            m.get("importance") == "high"
                            or (m.get("flag") or {}).get("flagStatus") == "flagged"
                            or m.get("inferenceClassification") == "focused"
                        ),
                        "reason": (
                            "High importance"
                            if m.get("importance") == "high"
                            else "Flagged"
                            if (m.get("flag") or {}).get("flagStatus") == "flagged"
                            else "Focused Inbox"
                            if m.get("inferenceClassification") == "focused"
                            else "Inbox"
                        ),
                        "is_read": bool(m.get("isRead")),
                        "sender": address,
                        "provider": "outlook",
                    }
                },
            )
        )
    return items


def parse_chats(chats: list[dict[str, Any]], me_id: str, since: datetime) -> list[RawItem]:
    items = []
    for c in chats:
        last = c.get("lastMessagePreview") or {}
        # `from` is null for system events and has no `user` for bot/app messages.
        sender = (last.get("from") or {}).get("user") or {}
        if (
            not last
            or last.get("isDeleted")
            or last.get("messageType") == "systemEventMessage"
            or sender.get("id") == me_id
            or not sender
        ):
            continue
        at = _dt(last.get("createdDateTime"))
        if at < since:
            continue
        text = html_to_text((last.get("body") or {}).get("content", ""))
        topic = c.get("topic")
        items.append(
            RawItem(
                source="teams",
                kind="chat",
                external_id=f"chat:{c['id']}:{last.get('id')}",
                thread_id=f"chat:{c['id']}",
                author=sender.get("displayName"),
                title=(f"{topic}: " if topic else "")
                + (text.splitlines()[0][:140] if text else "(attachment)"),
                body=text,
                url=c.get("webUrl"),
                received_at=at,
                raw={"chat_type": c.get("chatType")},
            )
        )
    return items


def parse_events(events: list[dict[str, Any]]) -> list[RawItem]:
    items = []
    for e in events:
        if e.get("isCancelled"):
            continue
        start = _dt((e.get("start") or {}).get("dateTime"))
        join = (e.get("onlineMeeting") or {}).get("joinUrl")
        organizer = ((e.get("organizer") or {}).get("emailAddress") or {}).get("name")
        location = (e.get("location") or {}).get("displayName") or ""
        items.append(
            RawItem(
                source="outlook",
                kind="meeting",
                external_id=f"event:{e['id']}:{start.isoformat()}",
                thread_id=f"event:{e['id']}",
                author=organizer,
                title=e.get("subject") or "(no title)",
                body=f"{location}".strip(),
                url=join or e.get("webLink"),
                received_at=start,
                raw={"end": (e.get("end") or {}).get("dateTime"), "join_url": join},
            )
        )
    return items


# ---------------------------------------------------------------- connector


class MsGraphConnector:
    id = "msgraph"
    sources = {"outlook", "teams"}
    kinds = {"email", "announcement", "chat", "meeting"}

    def __init__(
        self,
        auth: GraphAuth,
        *,
        announcement_senders: list[str] | None = None,
        focused_only: bool = True,
        unread_only: bool = True,
        email_only: bool = False,
        client: httpx.AsyncClient | None = None,
        now: Any = None,
    ) -> None:
        self.auth = auth
        self._senders = {s.lower() for s in (announcement_senders or [])}
        self._focused_only = focused_only
        self._unread_only = unread_only
        self.email_only = email_only
        self._client = client or httpx.AsyncClient(base_url=GRAPH, timeout=TIMEOUT_S)
        self._now = now or (lambda: datetime.now(UTC))
        self._me: dict[str, Any] | None = None

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        token = await self.auth.token()
        r = await self._client.get(
            path,
            params=params,
            headers={"Authorization": f"Bearer {token}", "Prefer": 'outlook.timezone="UTC"'},
        )
        if not r.is_success:
            try:
                body: dict[str, Any] | str = r.json()
            except ValueError:
                body = r.text
            h = health_for_graph(r.status_code, body)
            if r.status_code == 429 and r.headers.get("Retry-After"):
                h = ConnectorHealth(
                    h.state, f"{h.message} (retry after {r.headers['Retry-After']}s)"
                )
            raise ConnectorError(h)
        data: dict[str, Any] = r.json()
        return data

    async def _chats(self) -> dict[str, Any]:
        """Recent chats with their last message.

        The docs support $expand=lastMessagePreview, $orderby=lastMessagePreview/
        createdDateTime desc (descending only), and $top<=50 individually but never show
        all three together. If Graph rejects the combination, drop $orderby and sort here.
        """
        params: dict[str, Any] = {
            "$expand": "lastMessagePreview",
            "$top": MAX_CHATS,
            "$orderby": "lastMessagePreview/createdDateTime desc",
        }
        try:
            return await self._get("me/chats", params)
        except ConnectorError as exc:
            if not (exc.health.message or "").startswith("Graph 400"):
                raise
        params.pop("$orderby")
        data = await self._get("me/chats", params)
        data["value"] = sorted(
            data.get("value") or [],
            key=lambda c: (c.get("lastMessagePreview") or {}).get("createdDateTime") or "",
            reverse=True,
        )
        return data

    async def health(self) -> ConnectorHealth:
        try:
            self._me = await self._get("me", {"$select": "id,displayName,mail,userPrincipalName"})
        except ConnectorError as exc:
            return exc.health
        except httpx.HTTPError as exc:
            return ConnectorHealth("error", f"{type(exc).__name__}: {exc}")
        who = (
            self._me.get("mail") or self._me.get("userPrincipalName") or self._me.get("displayName")
        )
        return ConnectorHealth("ok", f"signed in as {who}")

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        if self._me is None:
            self._me = await self._get("me", {"$select": "id,displayName,mail,userPrincipalName"})
        now = self._now()
        fmt = "%Y-%m-%dT%H:%M:%SZ"

        mail_since = (now - timedelta(days=MAIL_LOOKBACK_DAYS)).strftime(fmt)
        # Graph requires $orderby properties to appear first in $filter.
        mail = await self._get(
            "me/mailFolders/inbox/messages",
            {
                "$filter": f"receivedDateTime ge {mail_since}"
                + (" and isRead eq false" if self._unread_only else ""),
                "$orderby": "receivedDateTime desc",
                "$top": MAX_MAIL,
                "$select": "id,subject,bodyPreview,from,receivedDateTime,webLink,conversationId,"
                "inferenceClassification,importance,flag,isRead",
            },
        )
        items = parse_mail(mail.get("value") or [], self._senders, self._focused_only)

        if self.email_only:
            return FetchResult(
                items=items, complete_kinds=set() if mail.get("@odata.nextLink") else {"email"}
            )

        chats = await self._chats()
        items += parse_chats(
            chats.get("value") or [], self._me["id"], now - timedelta(days=CHAT_LOOKBACK_DAYS)
        )

        events = await self._get(
            "me/calendarView",
            {
                "startDateTime": (now - timedelta(minutes=30)).strftime(fmt),
                "endDateTime": (now + timedelta(hours=CALENDAR_HOURS)).strftime(fmt),
                "$select": "id,subject,start,end,onlineMeeting,webLink,organizer,"
                "isCancelled,location",
                "$orderby": "start/dateTime",
                "$top": 50,
            },
        )
        items += parse_events(events.get("value") or [])
        # Unread mail and the calendar window are complete sets: read mail and
        # cancelled/past meetings leave the screen on their own. Mail only when it all fit on
        # one page: mail that wasn't fetched must never be resolved.
        complete = {"meeting"} | (set() if mail.get("@odata.nextLink") else {"email"})
        return FetchResult(items=items, complete_kinds=complete)
