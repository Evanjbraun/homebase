"""Activity detection from raw PTY output.

- Strip ANSI escape sequences before matching.
- A screen showing at least two interactive-prompt hints (e.g. "Enter to select" and
  "Esc to cancel") means the agent is waiting for the user.
- Output that has gone quiet for READY_AFTER_S means the session is ready (idle at its
  prompt). Quiet alone is enough for Codex; Claude Code's TUI keeps
  repainting a spinner while working, so for it quiet-for-longer is the signal too.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]|\x1b"
)
# Cursor moves: forward (C), column absolute (G), position (H/f).
CURSOR_MOVE_RE = re.compile(r"\x1b\[[0-9;]*[CGHf]")
WAITING_PATTERNS = (
    "Enter to select",
    "Enter to confirm",
    "↑/↓ to navigate",
    "Esc to cancel",
    "to navigate",
    "Do you want to",
    "(y/n)",
    "[y/N]",
    "Allow command?",
    "approve",
)
READY_AFTER_S = 4.0
TAIL_CHARS = 4000


def strip_ansi(s: str) -> str:
    # TUIs position words with cursor moves instead of spaces (Claude Code uses
    # column-absolute "ESC[8G"); turn each move into a space so "Enter to confirm"
    # doesn't collapse into "Entertoconfirm".
    return ANSI_RE.sub("", CURSOR_MOVE_RE.sub(" ", s))


def is_waiting_output(text: str) -> bool:
    clean = re.sub(r"[ \t]+", " ", strip_ansi(text))
    return sum(1 for p in WAITING_PATTERNS if p in clean) >= 2


class ActivityTracker:
    """Feed it PTY output; ask it for working | awaiting_input | ready | exited."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tail = ""
        self._last_output = clock()
        self.exited = False

    def feed(self, data: str) -> None:
        self._tail = (self._tail + data)[-TAIL_CHARS:]
        self._last_output = self._clock()

    def user_input(self) -> None:
        # Typing answers a prompt: stop reporting "waiting" until new output says so.
        self._tail = ""

    @property
    def idle_seconds(self) -> float:
        return self._clock() - self._last_output

    @property
    def status(self) -> str:
        if self.exited:
            return "exited"
        if is_waiting_output(self._tail):
            return "awaiting_input"
        if self._clock() - self._last_output >= READY_AFTER_S:
            return "ready"
        return "working"
