"""Run the user's own logged-in `codex` CLI via `codex exec --json`."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from typing import Any

from ._proc import capture, failure_kind, run_cli
from .base import ProviderError, ProviderResult, ProviderStatus, Usage

# Verified against `codex exec --help` (codex-cli 0.17x).
OPTIONAL_FLAGS = (
    "--output-schema",
    "--ephemeral",
    "--ignore-user-config",
    "--skip-git-repo-check",
    "--sandbox",
    "--config",
)
# Codex's reasoning levels; Claude's xhigh/max map to its highest.
CODEX_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}


def parse_flags(help_text: str) -> dict[str, bool]:
    return {
        f: re.search(rf"(^|[\s,]){re.escape(f)}\b", help_text, re.M) is not None
        for f in OPTIONAL_FLAGS
    }


def parse_events(jsonl: str) -> tuple[Any, str, Usage, str | None]:
    """Fold a `codex exec --json` event stream into (parsed, text, usage, error).

    Codex reports input_tokens *including* cached input (OpenAI convention); we convert
    to Anthropic semantics so totals are comparable across providers.
    """
    text, error = "", None
    usage = Usage()
    for line in jsonl.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            text = ev["item"].get("text") or ""
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            cached = int(u.get("cached_input_tokens") or 0)
            usage.input_tokens += max(0, int(u.get("input_tokens") or 0) - cached)
            usage.cache_read_tokens += cached
            usage.cache_write_tokens += int(u.get("cache_write_input_tokens") or 0)
            usage.output_tokens += int(u.get("output_tokens") or 0)
            r = u.get("reasoning_output_tokens")
            if r is not None:
                usage.reasoning_tokens = (usage.reasoning_tokens or 0) + int(r)
        elif t in ("turn.failed", "error"):
            err = ev.get("error") or {}
            error = (
                (err.get("message") if isinstance(err, dict) else None)
                or ev.get("message")
                or json.dumps(ev)
            )
    parsed = None
    if text:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
    return parsed, text, usage, error


class CodexCLI:
    id = "codex_cli"

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary
        self._status: ProviderStatus | None = None

    async def available(self) -> ProviderStatus:
        if self._status and self._status.available:
            return self._status
        path = self._binary or shutil.which("codex")
        if not path:
            return ProviderStatus(self.id, False, message="`codex` not found on PATH")
        version = (await capture([path, "--version"])).strip().splitlines()
        flags = parse_flags(await capture([path, "exec", "--help"]))
        ok = flags["--sandbox"]
        self._status = ProviderStatus(
            self.id,
            ok,
            version[0] if version else None,
            path,
            None if ok else "this codex version lacks --sandbox",
            flags,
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
            raise ProviderError("unavailable", status.message or "codex unavailable")
        f = status.flags
        stdin = f"{system}\n\n{prompt}"
        with tempfile.TemporaryDirectory(
            prefix="homebase-codex-", ignore_cleanup_errors=True
        ) as cwd:
            argv = [status.path, "exec", "--json", "--sandbox", "read-only", "--cd", cwd]
            for flag in ("--skip-git-repo-check", "--ephemeral", "--ignore-user-config"):
                if f.get(flag):  # --ignore-user-config also drops the user's MCP servers
                    argv.append(flag)
            if schema is not None and f.get("--output-schema"):
                schema_path = os.path.join(cwd, "schema.json")
                with open(schema_path, "w", encoding="utf-8") as fh:
                    json.dump(schema, fh)
                argv += ["--output-schema", schema_path]
            elif schema is not None:
                stdin += "\n\nRespond with only JSON matching this schema:\n" + json.dumps(schema)
            if model:
                argv += ["--model", model]
            if effort in CODEX_EFFORT and f.get("--config"):
                argv += ["-c", f"model_reasoning_effort={CODEX_EFFORT[effort]}"]
            argv.append("-")
            t0 = time.monotonic()
            code, out, err = await run_cli(argv, stdin=stdin, cwd=cwd, timeout_s=timeout_s)
        parsed, text, usage, error = parse_events(out)
        usage.duration_ms = int((time.monotonic() - t0) * 1000)  # codex doesn't report it
        if error or code != 0:
            msg = error or err.strip()[-500:] or f"exit {code}"
            kind = failure_kind(msg)
            raise ProviderError(kind, msg[:500], usage=usage)
        # codex exec --json doesn't report the model; record what we asked for.
        return ProviderResult(text, parsed, usage, model or "codex-default", raw=None)
