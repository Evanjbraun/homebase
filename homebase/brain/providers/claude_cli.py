"""Run the user's own logged-in `claude` CLI in print mode. Never touches its credentials."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from typing import Any

from ._proc import capture, failure_kind, run_cli
from .base import AgentRun, ProviderError, ProviderResult, ProviderStatus, ToolCall, Usage

# Flags verified against `claude --help` (v2.1.x). Detected at runtime, never assumed.
OPTIONAL_FLAGS = (
    "--json-schema",
    "--tools",
    "--strict-mcp-config",
    "--system-prompt",
    "--no-session-persistence",
    "--disable-slash-commands",
    # Agent (collector) runs only:
    "--allowedTools",
    "--permission-mode",
    "--setting-sources",
    "--mcp-config",
    "--verbose",
    "--max-budget-usd",
    "--effort",
)
# A read-only agent run is refused unless the CLI has every one of these.
AGENT_REQUIRED = (
    "--tools",
    "--allowedTools",
    "--permission-mode",
    "dontAsk",
    "--json-schema",
    "--system-prompt",
    "--verbose",
)


def parse_flags(help_text: str) -> dict[str, bool]:
    flags = {
        f: re.search(rf"(^|[\s,]){re.escape(f)}\b", help_text, re.M) is not None
        for f in OPTIONAL_FLAGS
    }
    flags["dontAsk"] = "dontAsk" in help_text  # a --permission-mode choice
    return flags


def parse_stream(
    jsonl: str,
) -> tuple[dict[str, Any] | None, list[ToolCall], list[str] | None, dict[str, str]]:
    """Fold `claude -p --output-format stream-json --verbose` into
    (final result object, tool calls, tools the CLI loaded, MCP server statuses)."""
    final: dict[str, Any] | None = None
    calls: dict[str, ToolCall] = {}
    order: list[str] = []
    tools: list[str] | None = None
    servers: dict[str, str] = {}
    for line in jsonl.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            if isinstance(ev.get("tools"), list):
                tools = [str(x) for x in ev["tools"]]
            for s in ev.get("mcp_servers") or []:
                if isinstance(s, dict) and s.get("name"):
                    servers[str(s["name"])] = str(s.get("status") or "unknown")
        elif t in ("assistant", "user"):
            content = (ev.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    calls[block["id"]] = ToolCall(str(block.get("name") or "?"))
                    order.append(block["id"])
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    calls[block["tool_use_id"]].ok = not block.get("is_error", False)
        elif t == "result":
            final = ev
    return final, [calls[i] for i in order], tools, servers


def parse_result(data: dict[str, Any]) -> tuple[Any, str, Usage, str | None]:
    """Normalize the final result object of `claude -p --output-format json`.

    Field names have shifted between CLI versions, so every lookup is defensive.
    """
    u = data.get("usage") or {}
    details = u.get("output_tokens_details") or {}
    model_usage = data.get("modelUsage") or {}
    model = next(iter(model_usage), None)
    reasoning = details.get("thinking_tokens")
    if reasoning is None and model:
        reasoning = model_usage[model].get("thinkingTokens")
    cost = data.get("total_cost_usd", data.get("cost_usd"))
    usage = Usage(
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0),
        cache_read_tokens=int(u.get("cache_read_input_tokens") or 0),
        reasoning_tokens=int(reasoning) if reasoning is not None else None,
        cost_usd=float(cost) if cost is not None else None,
        cost_source="reported" if cost is not None else "none",
        duration_ms=data.get("duration_ms"),
    )
    text = data.get("result") or ""
    parsed = data.get("structured_output")
    if parsed is None and text:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
    return parsed, text, usage, model


class ClaudeCLI:
    id = "claude_cli"

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary
        self._status: ProviderStatus | None = None

    def _path(self) -> str | None:
        return self._binary or shutil.which("claude")

    async def available(self) -> ProviderStatus:
        if self._status and self._status.available:
            return self._status
        path = self._path()
        if not path:
            return ProviderStatus(self.id, False, message="`claude` not found on PATH")
        version = (await capture([path, "--version"])).strip().splitlines()
        flags = parse_flags(await capture([path, "--help"]))
        ok = flags["--tools"]
        msg = None if ok else "this claude version lacks --tools; can't guarantee a zero-tool run"
        self._status = ProviderStatus(
            self.id, ok, version[0] if version else None, path, msg, flags
        )
        return self._status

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
        status = await self.available()
        if not status.available or not status.path:
            raise ProviderError("unavailable", status.message or "claude unavailable")
        f = status.flags
        argv = [status.path, "-p", "--output-format", "json", "--tools", ""]
        if f.get("--strict-mcp-config"):
            argv.append("--strict-mcp-config")  # no --mcp-config given => zero MCP servers
        if f.get("--no-session-persistence"):
            argv.append("--no-session-persistence")
        if f.get("--disable-slash-commands"):
            argv.append("--disable-slash-commands")
        stdin = prompt
        if f.get("--system-prompt"):
            argv += ["--system-prompt", system]
        else:
            stdin = f"{system}\n\n{prompt}"
        if schema is not None and f.get("--json-schema"):
            argv += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
        elif schema is not None:
            stdin += "\n\nRespond with only JSON matching this schema:\n" + json.dumps(schema)
        if model:
            argv += ["--model", model]
        if effort and f.get("--effort"):
            argv += ["--effort", effort]

        # Empty working dir: no project CLAUDE.md or settings get picked up.
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(
            prefix="homebase-claude-", ignore_cleanup_errors=True
        ) as cwd:
            code, out, err = await run_cli(argv, stdin=stdin, cwd=cwd, timeout_s=timeout_s)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        try:
            data = json.loads(out)
        except ValueError:
            kind = failure_kind(out + err)
            raise ProviderError(kind, (err or out).strip()[:500] or f"exit {code}") from None
        parsed, text, usage, used_model = parse_result(data)
        if usage.duration_ms is None:
            usage.duration_ms = elapsed_ms
        if data.get("is_error") or code != 0:
            kind = failure_kind(text + err)
            raise ProviderError(kind, (text or err or f"exit {code}")[:500], usage=usage)
        return ProviderResult(text, parsed, usage, used_model or model, raw=data)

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
    ) -> AgentRun:
        """Run with the user's MCP tools, but only the read tools named in `allowed_tools`.

        - `--tools ""`: no built-in tools (no shell, files, or web).
        - `--permission-mode dontAsk` + `--allowedTools`: any other tool is refused.
        - `--setting-sources project` in an empty temp dir: no user or project settings,
          so a user-level allow rule can't widen the list.
        - The transcript is audited: if an MCP tool outside the list ran anyway, the
          results are discarded and the run fails loudly.
        """
        status = await self.available()
        if not status.available or not status.path:
            raise ProviderError("unavailable", status.message or "claude unavailable")
        f = status.flags
        missing = [x for x in AGENT_REQUIRED if not f.get(x)]
        if missing:
            raise ProviderError(
                "unavailable",
                f"this claude version lacks {', '.join(missing)}; can't guarantee a read-only run",
            )
        argv = [
            status.path, "-p", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--permission-mode", "dontAsk",
        ]  # fmt: skip
        if allowed_tools:
            argv += ["--allowedTools", ",".join(allowed_tools)]
        if f.get("--setting-sources"):
            argv += ["--setting-sources", "project"]
        if mcp_config and f.get("--mcp-config"):
            argv += ["--mcp-config", mcp_config]  # adds Homebase's mcp.json servers
        for flag in ("--no-session-persistence", "--disable-slash-commands"):
            if f.get(flag):
                argv.append(flag)
        argv += ["--system-prompt", system]
        if schema is not None:
            argv += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
        if max_usd and f.get("--max-budget-usd"):
            argv += ["--max-budget-usd", f"{max_usd:.2f}"]
        if model:
            argv += ["--model", model]
        if effort and f.get("--effort"):
            argv += ["--effort", effort]
        # Load every MCP tool up front: with built-in tools off there is no tool search.
        env = {**os.environ, "ENABLE_TOOL_SEARCH": "false"}

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(
            prefix="homebase-collect-", ignore_cleanup_errors=True
        ) as cwd:
            code, out, err = await run_cli(
                argv, stdin=prompt, cwd=cwd, timeout_s=timeout_s, env=env
            )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        final, calls, tools, servers = parse_stream(out)
        if final is None:
            kind = failure_kind(out + err)
            raise ProviderError(kind, (err or out).strip()[-500:] or f"exit {code}")
        parsed, text, usage, used_model = parse_result(final)
        if usage.duration_ms is None:
            usage.duration_ms = elapsed_ms
        allowed = set(allowed_tools)
        escaped = sorted(
            {c.name for c in calls if c.name.startswith("mcp__") and c.name not in allowed and c.ok}
        )
        if escaped:
            raise ProviderError(
                "failed",
                f"a tool outside the allowlist ran ({', '.join(escaped)}); results discarded",
                usage=usage,
            )
        if final.get("is_error") or code != 0:
            kind = failure_kind(text + err)
            raise ProviderError(kind, (text or err or f"exit {code}")[:500], usage=usage)
        return AgentRun(
            ProviderResult(text, parsed, usage, used_model or model, raw=None),
            calls=calls,
            available_tools=tools,
            mcp_servers=servers,
        )
