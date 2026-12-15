"""GitHub connector: review requests, my PRs with failing checks or requested changes,
assigned PRs, mentions, and unread notifications. Uses the logged-in `gh` CLI when
available, else a PAT from the OS keyring. Read-only: this connector never writes to GitHub.

Works with github.com, GitHub Enterprise Server (`host = "github.example.com"`), and
GitHub Enterprise Cloud with data residency (`host = "example.ghe.com"`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from ..keystore import get_secret
from .base import ConnectorError, ConnectorHealth, FetchResult, RawItem

PAT_SECRET = "github_pat"  # github.com; other hosts: github_pat:<host>
DEFAULT_HOST = "github.com"
API = "https://api.github.com"
HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?$")
TIMEOUT_S = 30
MAX_PER_QUERY = 30
MENTION_WINDOW_DAYS = 14
FAILING_STATES = {"FAILURE", "ERROR"}
FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}

QUERY = """
query($rr: String!, $mine: String!, $assigned: String!, $mentions: String!, $n: Int!) {
  viewer { login }
  reviewRequests: search(query: $rr, type: ISSUE, first: $n) { nodes { ...PR } }
  mine: search(query: $mine, type: ISSUE, first: $n) { nodes { ...PR } }
  assigned: search(query: $assigned, type: ISSUE, first: $n) { nodes { ...PR } }
  mentions: search(query: $mentions, type: ISSUE, first: $n) {
    nodes {
      __typename
      ... on Issue { number title url updatedAt bodyText author { login }
                     repository { nameWithOwner } }
      ... on PullRequest { number title url updatedAt bodyText author { login }
                           repository { nameWithOwner } }
    }
  }
}
fragment PR on PullRequest {
  number title url updatedAt isDraft bodyText author { login } repository { nameWithOwner }
  headRefName reviewDecision
  latestReviews(last: 10) { nodes { state body submittedAt author { login } } }
  commits(last: 1) { nodes { commit { oid committedDate statusCheckRollup { state
    contexts(first: 50) { totalCount nodes { __typename
      ... on CheckRun { name conclusion status }
      ... on StatusContext { context state } } } } } } }
}
"""


# ---------------------------------------------------------------- hosts


def normalize_host(value: str | None) -> str:
    """'https://github.example.com/' -> 'github.example.com'. Raises ValueError if it
    isn't a plain host name."""
    host = (value or "").strip().lower()
    host = re.sub(r"^https?://", "", host).rstrip("/")
    if not host:
        return DEFAULT_HOST
    if not HOST_RE.match(host):
        raise ValueError(f"{value!r} isn't a host name like github.example.com")
    return host


def api_urls(host: str) -> tuple[str, str]:
    """(REST base, GraphQL URL) for a GitHub host."""
    if host == DEFAULT_HOST:
        return API, f"{API}/graphql"
    if host.endswith(".ghe.com"):
        return f"https://api.{host}", f"https://api.{host}/graphql"
    return f"https://{host}/api/v3", f"https://{host}/api/graphql"


def pat_secret(host: str) -> str:
    return PAT_SECRET if host == DEFAULT_HOST else f"{PAT_SECRET}:{host}"


# ---------------------------------------------------------------- transports


class Transport(Protocol):
    name: str

    async def check(self) -> ConnectorHealth: ...

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]: ...

    async def rest(self, path: str) -> Any: ...


def health_for_status(status: int | None, message: str) -> ConnectorHealth:
    low = message.lower()
    if status == 401 or "bad credentials" in low or "auth login" in low:
        return ConnectorHealth("needs_auth", message)
    if status == 429 or "rate limit" in low:
        return ConnectorHealth("rate_limited", message)
    if status == 403:
        return ConnectorHealth("forbidden", message)
    return ConnectorHealth("error", message)


class GhCliTransport:
    """`gh api`, as the user. Homebase never sees gh's token."""

    name = "gh"

    def __init__(self, path: str, host: str = DEFAULT_HOST) -> None:
        self.path = path
        self.host = host

    async def _run(self, args: list[str], stdin: str = "") -> tuple[int, str, str]:
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = await asyncio.create_subprocess_exec(
            self.path,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), TIMEOUT_S)
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            raise
        assert proc.returncode is not None
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def check(self) -> ConnectorHealth:
        code, out, err = await self._run(["auth", "status", "--hostname", self.host])
        if code != 0:
            login = "gh auth login" + ("" if self.host == DEFAULT_HOST else f" -h {self.host}")
            return ConnectorHealth(
                "needs_auth", f"gh is not logged in to {self.host}: run `{login}`"
            )
        m = re.search(rf"Logged in to {re.escape(self.host)} account (\S+)", out + err)
        where = "" if self.host == DEFAULT_HOST else f" on {self.host}"
        return ConnectorHealth("ok", f"via gh as {m.group(1)}{where}" if m else f"via gh{where}")

    def _raise(self, code: int, err: str) -> None:
        m = re.search(r"HTTP (\d{3})", err)
        raise ConnectorError(
            health_for_status(
                int(m.group(1)) if m else None, err.strip()[:300] or f"gh exit {code}"
            )
        )

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps({"query": query, "variables": variables})
        code, out, err = await self._run(
            ["api", "--hostname", self.host, "graphql", "--input", "-"], stdin=body
        )
        try:
            data: dict[str, Any] = json.loads(out)
        except ValueError:
            self._raise(code, err)
            raise
        if data.get("data") is None:
            self._raise(code, json.dumps(data.get("errors"))[:300] or err)
        return data

    async def rest(self, path: str) -> Any:
        code, out, err = await self._run(["api", "--hostname", self.host, path])
        if code != 0:
            self._raise(code, err)
        return json.loads(out)


class HttpTransport:
    """Personal access token from the OS keyring, over HTTPS."""

    name = "token"

    def __init__(
        self, token: str, client: httpx.AsyncClient | None = None, host: str = DEFAULT_HOST
    ) -> None:
        rest, self._graphql_url = api_urls(host)
        self._client = client or httpx.AsyncClient(
            base_url=rest,
            timeout=TIMEOUT_S,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "homebase-local",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def _check_response(self, r: httpx.Response) -> None:
        if r.is_success:
            return
        try:
            message = str(r.json().get("message", r.text))
        except ValueError:
            message = r.text
        if r.status_code == 403 and r.headers.get("x-ratelimit-remaining") == "0":
            raise ConnectorError(ConnectorHealth("rate_limited", message))
        raise ConnectorError(health_for_status(r.status_code, f"HTTP {r.status_code}: {message}"))

    async def check(self) -> ConnectorHealth:
        r = await self._client.get("/user")
        try:
            self._check_response(r)
        except ConnectorError as exc:
            return exc.health
        return ConnectorHealth("ok", f"via token as {r.json().get('login')}")

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        r = await self._client.post(
            self._graphql_url, json={"query": query, "variables": variables}
        )
        self._check_response(r)
        data: dict[str, Any] = r.json()
        if data.get("data") is None:
            raise ConnectorError(ConnectorHealth("error", json.dumps(data.get("errors"))[:300]))
        return data

    async def rest(self, path: str) -> Any:
        r = await self._client.get("/" + path.lstrip("/"))
        self._check_response(r)
        return r.json()


def resolve_transport(use_gh_cli: bool = True, host: str = DEFAULT_HOST) -> Transport | None:
    if use_gh_cli and (path := shutil.which("gh")):
        return GhCliTransport(path, host)
    token = get_secret(pat_secret(host))
    return HttpTransport(token, host=host) if token else None


# ---------------------------------------------------------------- parsing


def _ts(s: str | None) -> datetime:
    if not s:
        return datetime.now(UTC)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _ref(node: dict[str, Any]) -> str:
    return f"{node['repository']['nameWithOwner']}#{node['number']}"


def _login(node: dict[str, Any]) -> str | None:
    return (node.get("author") or {}).get("login")


def _pr_raw(pr: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """What a handoff needs to check a PR out: its repo, number, and branch."""
    return {
        "repo": pr["repository"]["nameWithOwner"],
        "number": pr["number"],
        "head": pr.get("headRefName"),
        **extra,
    }


def changes_requested(pr: dict[str, Any]) -> list[dict[str, Any]]:
    """The latest reviews that requested changes, if that's the PR's review decision."""
    if pr.get("reviewDecision") != "CHANGES_REQUESTED":
        return []
    reviews = (pr.get("latestReviews") or {}).get("nodes") or []
    return [r for r in reviews if r and r.get("state") == "CHANGES_REQUESTED"]


def failing_checks(commit: dict[str, Any]) -> tuple[list[str], int] | None:
    """Names of failing checks and the total count, or None if the rollup isn't failing."""
    rollup = commit.get("statusCheckRollup") or {}
    if rollup.get("state") not in FAILING_STATES:
        return None
    ctx = rollup.get("contexts") or {}
    failed = []
    for n in ctx.get("nodes") or []:
        if n.get("__typename") == "CheckRun" and n.get("conclusion") in FAILING_CONCLUSIONS:
            failed.append(n.get("name") or "check")
        elif n.get("__typename") == "StatusContext" and n.get("state") in FAILING_STATES:
            failed.append(n.get("context") or "status")
    return sorted(set(failed)), int(ctx.get("totalCount") or len(ctx.get("nodes") or []))


def api_to_html_url(
    api_url: str | None, fallback: str | None, host: str = DEFAULT_HOST
) -> str | None:
    """https://api.github.com/repos/o/r/pulls/1 -> https://github.com/o/r/pull/1. Only the
    configured host's API is rewritten (https://ghe.example.com/api/v3/repos/... for an
    Enterprise Server); anything else falls back."""
    rest = api_urls(host)[0] + "/repos/"
    if not api_url or not api_url.startswith(rest):
        return fallback
    m = re.match(r"([^/]+/[^/]+)/(pulls|issues|commits)/(\w+)$", api_url[len(rest) :])
    if not m:
        return fallback
    kind = {"pulls": "pull", "issues": "issues", "commits": "commit"}[m.group(2)]
    return f"https://{host}/{m.group(1)}/{kind}/{m.group(3)}"


def parse_graphql(data: dict[str, Any]) -> list[RawItem]:
    d = data["data"]
    items: list[RawItem] = []
    seen: set[str] = set()

    for pr in d["reviewRequests"]["nodes"]:
        if not pr:
            continue
        seen.add(pr["url"])
        items.append(
            RawItem(
                source="github",
                kind="pr_review",
                external_id=f"review:{_ref(pr)}",
                thread_id=f"gh:{_ref(pr)}",
                author=_login(pr),
                url=pr["url"],
                title=f"Review requested: {_ref(pr)} {pr['title']}"
                + (" (draft)" if pr.get("isDraft") else ""),
                body=pr.get("bodyText") or "",
                received_at=_ts(pr["updatedAt"]),
                raw=_pr_raw(pr),
            )
        )

    for pr in d["mine"]["nodes"]:
        if not pr:
            continue
        reviews = changes_requested(pr)
        if reviews:
            seen.add(pr["url"])
            who = sorted({_login(r) or "a reviewer" for r in reviews})
            latest = max(reviews, key=lambda r: r.get("submittedAt") or "")
            items.append(
                RawItem(
                    source="github",
                    kind="pr_changes",
                    external_id=f"changes:{_ref(pr)}",
                    thread_id=f"gh:{_ref(pr)}",
                    author=", ".join(who),
                    url=pr["url"],
                    title=f"Changes requested: {_ref(pr)} {pr['title']}",
                    body=(latest.get("body") or "").strip()
                    or f"{', '.join(who)} requested changes.",
                    received_at=_ts(latest.get("submittedAt") or pr["updatedAt"]),
                    raw=_pr_raw(pr, reviewers=who),
                )
            )
        commits = (pr.get("commits") or {}).get("nodes") or []
        commit = commits[0]["commit"] if commits else {}
        failing = failing_checks(commit)
        if failing is None:
            continue
        names, total = failing
        seen.add(pr["url"])
        items.append(
            RawItem(
                source="github",
                kind="pr_ci",
                external_id=f"ci:{_ref(pr)}:{commit.get('oid', '')}",
                thread_id=f"gh:{_ref(pr)}",
                author="ci",
                url=f"{pr['url']}/checks",
                title=f"Checks failing: {_ref(pr)} {pr['title']}",
                body=f"{len(names)} of {total} checks failed: {', '.join(names) or 'see checks'}.",
                received_at=_ts(commit.get("committedDate") or pr["updatedAt"]),
                raw=_pr_raw(pr, sha=commit.get("oid"), failed=names),
            )
        )

    for pr in d["assigned"]["nodes"]:
        if not pr or pr["url"] in seen:
            continue
        seen.add(pr["url"])
        items.append(
            RawItem(
                source="github",
                kind="pr_assigned",
                external_id=f"assigned:{_ref(pr)}",
                thread_id=f"gh:{_ref(pr)}",
                author=_login(pr),
                url=pr["url"],
                title=f"Assigned: {_ref(pr)} {pr['title']}",
                body=pr.get("bodyText") or "",
                received_at=_ts(pr["updatedAt"]),
            )
        )

    for node in d["mentions"]["nodes"]:
        if not node or not node.get("url") or node["url"] in seen:
            continue
        seen.add(node["url"])
        items.append(
            RawItem(
                source="github",
                kind="mention",
                external_id=f"mention:{_ref(node)}",
                thread_id=f"gh:{_ref(node)}",
                author=_login(node),
                url=node["url"],
                title=f"Mentioned in {_ref(node)} {node['title']}",
                body=node.get("bodyText") or "",
                received_at=_ts(node["updatedAt"]),
            )
        )
    return items


def parse_notifications(
    notifs: list[dict[str, Any]], seen_urls: set[str], host: str = DEFAULT_HOST
) -> list[RawItem]:
    items = []
    for n in notifs:
        subject, repo = n.get("subject") or {}, n.get("repository") or {}
        url = api_to_html_url(subject.get("url"), repo.get("html_url"), host)
        if url in seen_urls:
            continue  # already shown as a review request, mention, ...
        reason = str(n.get("reason", "update")).replace("_", " ")
        items.append(
            RawItem(
                source="github",
                kind="notification",
                external_id=f"notif:{n['id']}",
                thread_id=f"gh-notif:{n['id']}",
                author=repo.get("full_name"),
                url=url,
                title=f"{reason.capitalize()}: {subject.get('title', '')}",
                body=f"{subject.get('type', '')} in {repo.get('full_name', '')}",
                received_at=_ts(n.get("updated_at")),
                raw={"reason": n.get("reason"), "type": subject.get("type")},
            )
        )
    return items


# ---------------------------------------------------------------- connector


class GitHubConnector:
    id = "github"
    kinds = {"pr_review", "pr_changes", "pr_ci", "pr_assigned", "mention", "notification"}

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        use_gh_cli: bool = True,
        include_notifications: bool = True,
        host: str = DEFAULT_HOST,
    ) -> None:
        self._transport = transport
        self._use_gh_cli = use_gh_cli
        self._include_notifications = include_notifications
        self.host = host

    @property
    def pat_secret(self) -> str:
        return pat_secret(self.host)

    def _t(self) -> Transport | None:
        return self._transport or resolve_transport(self._use_gh_cli, self.host)

    async def health(self) -> ConnectorHealth:
        t = self._t()
        if t is None:
            return ConnectorHealth(
                "needs_auth",
                f"Install and log in to the gh CLI for {self.host}, or add a personal access token",
            )
        try:
            return await t.check()
        except (OSError, TimeoutError, httpx.HTTPError) as exc:
            return ConnectorHealth("error", f"{type(exc).__name__}: {exc}")

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        t = self._t()
        if t is None:
            raise ConnectorError(ConnectorHealth("needs_auth", "no gh CLI or token"))
        mention_since = (datetime.now(UTC) - timedelta(days=MENTION_WINDOW_DAYS)).date()
        data = await t.graphql(
            QUERY,
            {
                "rr": "is:pr is:open review-requested:@me archived:false",
                "mine": "is:pr is:open author:@me archived:false",
                "assigned": "is:pr is:open assignee:@me archived:false",
                "mentions": f"mentions:@me is:open updated:>={mention_since.isoformat()}",
                "n": MAX_PER_QUERY,
            },
        )
        items = parse_graphql(data)
        complete = {"pr_review", "pr_changes", "pr_ci", "pr_assigned", "mention"}
        if self._include_notifications:
            notifs = await t.rest("notifications?per_page=50")
            items += parse_notifications(notifs, {i.url for i in items if i.url}, self.host)
            complete.add("notification")
        return FetchResult(items=items, cursor=None, complete_kinds=complete)
