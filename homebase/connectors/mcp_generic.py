"""Generic MCP source: call one tool on a user-configured MCP server, map results to items.

Servers come from <data dir>/mcp.json, the same `mcpServers` shape Claude Desktop and
Claude Code use (stdio `command`/`args`/`env`, or streamable-HTTP `url`). Each
[[connectors.mcp]] entry in config.toml names a server, a tool, its arguments, and how
to map each result record to an item: a simple dot-path field map, or a small Python
mapper module in <data dir>/mappers/.

MCP tool calls happen here, in the connector layer, never inside a model call.
Uses the official `mcp` SDK (v2 API: ClientSession, stdio_client, streamable_http_client).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from ..mcp_config import refs, resolve
from .base import ConnectorError, ConnectorHealth, FetchResult, RawItem

CALL_TIMEOUT_S = 60
MAX_RECORDS = 200
ITEM_FIELDS = (
    "external_id",
    "title",
    "body",
    "url",
    "author",
    "received_at",
    "thread_id",
    "email_important",
    "email_is_read",
    "email_reason",
)


@dataclass
class McpSourceConfig:
    name: str
    server: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    kind: str = "ticket"
    map: dict[str, str] = field(default_factory=dict)
    mapper: str | None = None
    items_path: str | None = None
    complete: bool = True  # the tool returns the full current set (e.g. "my open issues")
    enabled: bool = True

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> McpSourceConfig:
        missing = [k for k in ("name", "server", "tool") if not d.get(k)]
        if missing:
            raise ValueError(f"[[connectors.mcp]] entry missing {', '.join(missing)}")
        if not d.get("map") and not d.get("mapper"):
            raise ValueError(f"mcp source {d['name']!r}: needs `map` or `mapper`")
        return cls(
            name=str(d["name"]),
            server=str(d["server"]),
            tool=str(d["tool"]),
            args=dict(d.get("args") or {}),
            kind=str(d.get("kind", "ticket")),
            map={str(k): str(v) for k, v in (d.get("map") or {}).items()},
            mapper=d.get("mapper"),
            items_path=d.get("items_path"),
            complete=bool(d.get("complete", True)),
            enabled=bool(d.get("enabled", True)),
        )


def load_mcp_servers(data_dir: Path) -> dict[str, dict[str, Any]]:
    path = data_dir / "mcp.json"
    if not path.exists():
        return {}
    servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}
    return {str(k): dict(v) for k, v in servers.items()}


# ---------------------------------------------------------------- result -> records


def dig(obj: Any, path: str) -> Any:
    """Dot path into dicts/lists: 'fields.summary', 'labels.0.name'."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def result_payload(result: Any) -> Any:
    """Structured content if the tool returned it, else the text content parsed as JSON."""
    if getattr(result, "is_error", False):
        texts = [getattr(c, "text", "") for c in getattr(result, "content", []) or []]
        raise ConnectorError(ConnectorHealth("error", "tool error: " + " ".join(texts)[:300]))
    structured = getattr(result, "structured_content", None)
    # MCP v2 wraps primitive returns as {"result": <scalar>}; treat those as text.
    wrapped_scalar = (
        isinstance(structured, dict)
        and set(structured) == {"result"}
        and not isinstance(structured["result"], dict | list)
    )
    if structured is not None and not wrapped_scalar:
        return structured
    texts = [c.text for c in getattr(result, "content", []) or [] if hasattr(c, "text")]
    joined = "\n".join(texts).strip()
    if not joined:
        return []
    try:
        return json.loads(joined)
    except ValueError:
        return [{"title": t} for t in texts]  # plain text: one item per text block


def records_from(payload: Any, items_path: str | None) -> list[dict[str, Any]]:
    if items_path:
        payload = dig(payload, items_path)
    if isinstance(payload, dict):
        # {"result": [...]} / {"issues": [...]}: take the first list of objects
        lists = [v for v in payload.values() if isinstance(v, list)]
        payload = lists[0] if lists else [payload]
    if not isinstance(payload, list):
        return []
    return [r for r in payload if isinstance(r, dict)][:MAX_RECORDS]


def _to_dt(v: Any) -> datetime:
    if isinstance(v, int | float):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, UTC)
    if isinstance(v, str) and v:
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def load_mapper(data_dir: Path, name: str) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Import <data dir>/mappers/<name>.py and return its `map(record)` function.

    Mappers are the user's own code, loaded only from their data folder.
    """
    if not name.replace("_", "").isalnum():
        raise ValueError(f"mapper name must be a plain module name: {name!r}")
    path = data_dir / "mappers" / f"{name}.py"
    if not path.exists():
        raise FileNotFoundError(f"mapper not found: {path}")
    spec = importlib.util.spec_from_file_location(f"homebase_mapper_{name}", path)
    assert spec and spec.loader
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "map", None)
    if not callable(fn):
        raise ValueError(f"mapper {name!r} must define map(record) -> dict | None")
    return fn  # type: ignore[no-any-return]


def to_item(
    cfg: McpSourceConfig,
    rec: dict[str, Any],
    mapper: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
) -> RawItem | None:
    if mapper is not None:
        fields = mapper(rec)
        if not fields:
            return None
    else:
        fields = {k: dig(rec, path) for k, path in cfg.map.items() if k in ITEM_FIELDS}
    ext = fields.get("external_id")
    title = fields.get("title")
    if ext is None or not title:
        return None  # can't dedupe or show it
    raw: dict[str, Any] = {"record_keys": sorted(rec)[:30]}
    if (fields.get("kind") or cfg.kind) == "email":
        raw["email"] = {
            "important": fields.get("email_important") in (True, "true", "True", 1),
            "is_read": fields.get("email_is_read") in (True, "true", "True", 1),
            "reason": str(fields.get("email_reason") or "Inbox"),
        }
    return RawItem(
        source=cfg.name,
        kind=str(fields.get("kind") or cfg.kind),
        external_id=str(ext),
        title=str(title)[:300],
        body=str(fields.get("body") or ""),
        url=str(fields["url"]) if fields.get("url") else None,
        author=str(fields["author"]) if fields.get("author") else None,
        thread_id=str(fields.get("thread_id") or f"{cfg.name}:{ext}"),
        received_at=_to_dt(fields.get("received_at")),
        raw=raw,
    )


# ---------------------------------------------------------------- connector


class McpConnector:
    def __init__(
        self, cfg: McpSourceConfig, data_dir: Path, servers: dict[str, dict[str, Any]] | None = None
    ) -> None:
        self.cfg = cfg
        self.id = f"mcp:{cfg.name}"
        self.sources = {cfg.name}
        self.kinds = {cfg.kind}
        self.default_enabled = cfg.enabled
        self.data_dir = data_dir
        self._servers = servers

    def _server(self) -> dict[str, Any]:
        servers = self._servers if self._servers is not None else load_mcp_servers(self.data_dir)
        server = servers.get(self.cfg.server)
        if server is None:
            raise ConnectorError(
                ConnectorHealth(
                    "error", f"server {self.cfg.server!r} not found in {self.data_dir / 'mcp.json'}"
                )
            )
        resolved, missing = resolve({self.cfg.server: server})  # ${VAR}: env, then keyring
        if missing:
            unset = refs(missing[self.cfg.server])
            raise ConnectorError(
                ConnectorHealth("error", f"server {self.cfg.server!r} needs {unset}")
            )
        return resolved[self.cfg.server]

    async def health(self) -> ConnectorHealth:
        try:
            server = self._server()
            if self.cfg.mapper:
                load_mapper(self.data_dir, self.cfg.mapper)
        except ConnectorError as exc:
            return exc.health
        except (ValueError, FileNotFoundError, SyntaxError, OSError) as exc:
            return ConnectorHealth("error", f"{type(exc).__name__}: {exc}")
        if "url" not in server and not shutil.which(str(server.get("command", ""))):
            return ConnectorHealth("error", f"command not found: {server.get('command')!r}")
        return ConnectorHealth("ok", f"{self.cfg.server} → {self.cfg.tool}")

    async def call(self) -> Any:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        server = self._server()
        if "url" in server:
            from mcp.client.streamable_http import streamable_http_client

            transport = streamable_http_client(str(server["url"]))
        else:
            command = shutil.which(str(server["command"])) or str(server["command"])
            env = {**os.environ, **{k: str(v) for k, v in (server.get("env") or {}).items()}}
            params = StdioServerParameters(
                command=command, args=[str(a) for a in server.get("args") or []], env=env
            )
            transport = stdio_client(params)
        async with transport as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write, read_timeout_seconds=CALL_TIMEOUT_S) as session:
                await session.initialize()
                return await session.call_tool(self.cfg.tool, self.cfg.args)

    async def fetch(self, since: datetime | None, cursor: str | None) -> FetchResult:
        mapper = load_mapper(self.data_dir, self.cfg.mapper) if self.cfg.mapper else None
        try:
            result = await self.call()
        except ConnectorError:
            raise
        except Exception as exc:  # server crashed, timed out, auth needed, ...
            raise ConnectorError(
                ConnectorHealth(
                    "error",
                    f"MCP call {self.cfg.server}/{self.cfg.tool} failed: "
                    f"{type(exc).__name__}: {exc}"[:400],
                )
            ) from exc
        records = records_from(result_payload(result), self.cfg.items_path)
        items = [i for r in records if (i := to_item(self.cfg, r, mapper)) is not None]
        return FetchResult(
            items=items, complete_kinds={self.cfg.kind} if self.cfg.complete else set()
        )
