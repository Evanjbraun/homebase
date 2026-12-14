"""Read-only Gmail inbox with desktop OAuth, PKCE, and OS-keyring refresh tokens."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import secrets
import time
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any, Protocol
from urllib.parse import quote, urlencode

import httpx

from ..keystore import delete_secret, get_secret, set_secret
from .base import ConnectorError, ConnectorHealth, FetchResult, RawItem

API = "https://gmail.googleapis.com/gmail/v1/users/me/"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CLIENT_SECRET = "gmail_client_secret"
SESSION_SECRET = "gmail_session"
MAX_MESSAGES = 100
LOGIN_TTL_S = 600


def _auth_error(message: str) -> ConnectorError:
    return ConnectorError(ConnectorHealth("needs_auth", message))


class MailAuth(Protocol):
    async def token(self) -> str: ...


class GmailAuth:
    def __init__(self, client_id: str = "", *, client: httpx.AsyncClient | None = None) -> None:
        self.client_id = client_id
        self._client = client or httpx.AsyncClient(timeout=30)
        self._lock = asyncio.Lock()
        self._access = ""
        self._expires = 0.0
        self._pending: dict[str, Any] | None = None
        self._generation = 0

    def account_name(self) -> str | None:
        saved = self._session()
        return str(saved["account"]) if saved.get("account") else None

    def _session(self) -> dict[str, Any]:
        try:
            data = json.loads(get_secret(SESSION_SECRET) or "{}")
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) and data.get("client_id") == self.client_id else {}

    def begin_login(self, redirect_uri: str) -> str:
        if not self.client_id.endswith(".apps.googleusercontent.com"):
            raise _auth_error("Set your Google Desktop app client ID first (docs/email-setup.md).")
        if not get_secret(CLIENT_SECRET):
            raise _auth_error("Save your Google Desktop app client secret first.")
        verifier = secrets.token_urlsafe(48)
        self._generation += 1
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(
            b"="
        )
        self._pending = {
            "state": secrets.token_urlsafe(32),
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "started": time.monotonic(),
            "generation": self._generation,
        }
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": SCOPE,
                "access_type": "offline",
                "prompt": "consent select_account",
                "state": self._pending["state"],
                "code_challenge": challenge.decode(),
                "code_challenge_method": "S256",
            }
        )

    async def finish_login(self, state: str, code: str, error: str = "") -> None:
        pending = self._pending
        if (
            not pending
            or not secrets.compare_digest(state, pending["state"])
            or time.monotonic() - pending["started"] > LOGIN_TTL_S
        ):
            raise _auth_error("Sign-in expired or was not started here. Start sign-in again.")
        self._pending = None  # one-time state, including denied consent
        if error or not code:
            raise _auth_error("Google sign-in was cancelled or denied. You can try again.")
        async with self._lock:
            data = await self._exchange(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": pending["redirect_uri"],
                    "code_verifier": pending["verifier"],
                }
            )
            granted = str(data.get("scope", SCOPE)).split()
            if SCOPE not in granted or not data.get("refresh_token"):
                raise _auth_error(
                    "Google did not grant offline, read-only Gmail access. Sign in again."
                )
            access = str(data["access_token"])
            profile = await self._client.get(
                API + "profile", headers={"Authorization": f"Bearer {access}"}
            )
            if not profile.is_success:
                raise _auth_error(
                    "Could not verify the Gmail account. Check Gmail API access and retry."
                )
            account = str(profile.json().get("emailAddress") or "")
            if pending["generation"] != self._generation:
                raise _auth_error("This sign-in was cancelled. Start sign-in again.")
            set_secret(
                SESSION_SECRET,
                json.dumps(
                    {
                        "client_id": self.client_id,
                        "refresh_token": data["refresh_token"],
                        "account": account,
                    }
                ),
            )
            self._accept(data)

    async def _exchange(self, fields: dict[str, str]) -> dict[str, Any]:
        response = await self._client.post(
            TOKEN_URL,
            data={
                **fields,
                "client_id": self.client_id,
                "client_secret": get_secret(CLIENT_SECRET) or "",
            },
        )
        if not response.is_success:
            # Never surface token responses or request bodies in UI errors.
            raise _auth_error(
                "Google sign-in expired, was revoked, or has invalid app credentials. "
                "Sign in again."
            )
        data: dict[str, Any] = response.json()
        if not data.get("access_token"):
            raise _auth_error("Google returned no access token. Sign in again.")
        return data

    def _accept(self, data: dict[str, Any]) -> None:
        self._access = str(data["access_token"])
        self._expires = time.monotonic() + max(0, int(data.get("expires_in", 3600)) - 60)

    async def token(self) -> str:
        async with self._lock:
            if self._access and time.monotonic() < self._expires:
                return self._access
            saved = self._session()
            if not saved.get("refresh_token"):
                raise _auth_error(
                    "Not signed in to Gmail: use Connect Gmail on the Connectors page."
                )
            generation = self._generation
            data = await self._exchange(
                {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]}
            )
            if generation != self._generation:
                raise _auth_error("Gmail was disconnected while refreshing. Sign in again.")
            self._accept(data)
            return self._access

    def sign_out(self) -> None:
        self._generation += 1
        delete_secret(SESSION_SECRET)
        self._access, self._expires, self._pending = "", 0.0, None


def parse_message(message: dict[str, Any], account: str = "") -> RawItem | None:
    labels = set(message.get("labelIds") or [])
    if "INBOX" not in labels or labels & {"SPAM", "TRASH"}:
        return None
    headers = {
        h["name"].lower(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])
    }
    name, address = parseaddr(headers.get("from", ""))
    flagged = bool(labels & {"IMPORTANT", "STARRED"})
    primary = "CATEGORY_PERSONAL" in labels
    important = flagged or primary
    reason = (
        "Starred"
        if "STARRED" in labels
        else "Marked important"
        if flagged
        else "Primary inbox"
        if primary
        else "Inbox"
    )
    ident = str(message["id"])
    thread = str(message.get("threadId") or ident)
    return RawItem(
        source="gmail",
        kind="email",
        external_id=f"mail:{ident}",
        thread_id=f"mail:{thread}",
        title=headers.get("subject") or "(no subject)",
        author=name or address or None,
        body=html.unescape(message.get("snippet") or ""),
        received_at=datetime.fromtimestamp(int(message["internalDate"]) / 1000, UTC),
        url=(
            f"https://mail.google.com/mail/u/?authuser={quote(account, safe='')}"
            f"#inbox/{quote(thread, safe='')}"
        ),
        raw={
            "email": {
                "important": important,
                "reason": reason,
                "is_read": "UNREAD" not in labels,
                "sender": address,
                "provider": "gmail",
            }
        },
    )


class GmailConnector:
    id = "gmail"
    sources = {"gmail"}
    kinds = {"email"}

    def __init__(self, auth: MailAuth, *, client: httpx.AsyncClient | None = None) -> None:
        self.auth = auth
        self._client = client or httpx.AsyncClient(base_url=API, timeout=30)
        self._account = ""

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        token = await self.auth.token()
        response = await self._client.get(
            path, params=params, headers={"Authorization": f"Bearer {token}"}
        )
        if not response.is_success:
            status = response.status_code
            if status == 401:
                raise _auth_error("Gmail authorization expired. Sign in again.")
            if status == 429:
                raise ConnectorError(
                    ConnectorHealth("rate_limited", "Gmail rate limit reached. Try later.")
                )
            if status == 403:
                raise ConnectorError(
                    ConnectorHealth(
                        "forbidden",
                        "Gmail access denied. Enable the Gmail API and grant read-only access; "
                        "Workspace approval may be required.",
                    )
                )
            raise ConnectorError(ConnectorHealth("error", f"Gmail request failed (HTTP {status})."))
        data: dict[str, Any] = response.json()
        return data

    async def health(self) -> ConnectorHealth:
        try:
            profile = await self._get("profile")
            self._account = str(profile.get("emailAddress") or "")
            return ConnectorHealth("ok", f"signed in as {self._account}")
        except ConnectorError as exc:
            return exc.health
        except httpx.HTTPError:
            return ConnectorHealth("error", "Could not reach Gmail. Check your connection.")

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        listing = await self._get(
            "messages",
            {
                "q": "in:inbox newer_than:7d -in:spam -in:trash",
                "maxResults": MAX_MESSAGES,
                "includeSpamTrash": "false",
            },
        )
        items = []
        for entry in listing.get("messages") or []:
            message = await self._get(
                f"messages/{quote(str(entry['id']), safe='')}", {"format": "metadata"}
            )
            item = parse_message(message, self._account)
            if item is not None:
                items.append(item)
        # A truncated page must never resolve messages that were simply not fetched.
        return FetchResult(
            items, complete_kinds=set() if listing.get("nextPageToken") else {"email"}
        )
