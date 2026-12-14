"""Subprocess helper shared by the CLI providers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys

from .base import ErrorKind, ProviderError


async def run_cli(
    argv: list[str],
    *,
    stdin: str,
    cwd: str,
    timeout_s: float,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a CLI with the prompt on stdin. Kills the process on timeout or cancellation."""
    kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env if env is not None else os.environ.copy(),
            **kwargs,  # type: ignore[arg-type]
        )
    except OSError as exc:
        raise ProviderError("unavailable", f"could not start {argv[0]}: {exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode("utf-8")), timeout_s)
    except TimeoutError as exc:
        _kill(proc)
        raise ProviderError("timeout", f"{argv[0]} timed out after {timeout_s:.0f}s") from exc
    except asyncio.CancelledError:
        _kill(proc)  # kill switch: stop the CLI, not just our wait
        raise
    assert proc.returncode is not None
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _kill(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


async def capture(argv: list[str], timeout_s: float = 15) -> str:
    try:
        code, out, err = await run_cli(argv, stdin="", cwd=os.getcwd(), timeout_s=timeout_s)
    except ProviderError:
        return ""
    return out + err


RATE_LIMIT_HINTS = ("rate limit", "rate_limit", "usage limit", "429", "too many requests")


def looks_rate_limited(text: str) -> bool:
    t = text.lower()
    return any(h in t for h in RATE_LIMIT_HINTS)


def failure_kind(text: str) -> ErrorKind:
    return "rate_limited" if looks_rate_limited(text) else "failed"
