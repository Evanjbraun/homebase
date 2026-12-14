"""Read an existing Windows console and relay an explicit user's message to it.

The helper attaches to the selected process's console without focusing a window or
using the clipboard. Prompt text travels on stdin, never in shell command arguments.
Only the authenticated WebSocket user-input handler calls send_prompt().
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

MAX_PROMPT_CHARS = 8192
_SEND_LOCK = threading.Lock()


def validate_prompt(text: str) -> None:
    if not text.strip():
        raise ValueError("Write a message first.")
    if len(text) > MAX_PROMPT_CHARS:
        raise ValueError("The message is too long.")
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError("Send a single line. Use the original terminal for multiline input.")


def _helper(operation: str, pid: int, started_ts: float, text: str = "") -> dict[str, Any]:
    if sys.platform != "win32":
        raise ValueError("Direct terminal control is available on Windows.")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "homebase.agents.console_helper"],
            input=json.dumps(
                {"operation": operation, "pid": pid, "started": started_ts, "text": text}
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=8,
            cwd=Path(__file__).resolve().parents[2],
            # DETACHED_PROCESS lets the Windows venv launcher open a new terminal
            # for its child interpreter. CREATE_NO_WINDOW also keeps that child hidden.
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise OSError("Terminal timed out. Check the original before sending again.") from None
    try:
        data: dict[str, Any] = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise OSError("Could not communicate with the terminal helper.") from None
    if result.returncode or not data.get("ok"):
        raise ValueError(str(data.get("error") or "Could not access this terminal."))
    return data


def read_screen(pid: int, started_ts: float) -> dict[str, Any]:
    return _helper("read", pid, started_ts)


def send_prompt(pid: int, started_ts: float, text: str) -> None:
    validate_prompt(text)
    # Keep each text + Enter sequence together across simultaneous browser clients.
    with _SEND_LOCK:
        _helper("send", pid, started_ts, text)
