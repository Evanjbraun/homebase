"""Short-lived Win32 console client. No focus changes and no input reads.

Prompt text is written once, followed by a separate Enter after the paste settles.
Screen reads do not consume input or alter the original terminal. PID/start-time
identity is checked inside the helper immediately before accessing the console.
"""

from __future__ import annotations

import ctypes
import json
import sys
import time
from ctypes import wintypes as w
from typing import Any

from .console_io import validate_prompt
from .focus import process_matches


class Coord(ctypes.Structure):
    _fields_ = [("x", w.SHORT), ("y", w.SHORT)]


class Rect(ctypes.Structure):
    _fields_ = [("left", w.SHORT), ("top", w.SHORT), ("right", w.SHORT), ("bottom", w.SHORT)]


class ScreenInfo(ctypes.Structure):
    _fields_ = [
        ("size", Coord),
        ("cursor", Coord),
        ("attrs", w.WORD),
        ("window", Rect),
        ("max_size", Coord),
    ]


class Char(ctypes.Union):
    _fields_ = [("unicode", w.WCHAR), ("ascii", ctypes.c_char)]


class CharInfo(ctypes.Structure):
    _fields_ = [("char", Char), ("attrs", w.WORD)]


class KeyEvent(ctypes.Structure):
    _fields_ = [
        ("down", w.BOOL),
        ("repeat", w.WORD),
        ("vk", w.WORD),
        ("scan", w.WORD),
        ("char", Char),
        ("control", w.DWORD),
    ]


class Event(ctypes.Union):
    _fields_ = [("key", KeyEvent), ("padding", ctypes.c_byte * 16)]


class InputRecord(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("event", Event)]


def _api() -> Any:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.AttachConsole.argtypes = [w.DWORD]
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.GetConsoleScreenBufferInfo.argtypes = [w.HANDLE, ctypes.POINTER(ScreenInfo)]
    k.ReadConsoleOutputW.argtypes = [
        w.HANDLE,
        ctypes.POINTER(CharInfo),
        Coord,
        Coord,
        ctypes.POINTER(Rect),
    ]
    k.WriteConsoleInputW.argtypes = [
        w.HANDLE,
        ctypes.POINTER(InputRecord),
        w.DWORD,
        ctypes.POINTER(w.DWORD),
    ]
    k.GetNumberOfConsoleInputEvents.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    return k


def _open(k: Any, name: str, access: int) -> Any:
    handle = k.CreateFileW(name, access, 3, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError("Could not open the selected console.")
    return handle


def _read(k: Any) -> dict[str, Any]:
    handle = _open(k, "CONOUT$", 0x80000000)
    try:
        info = ScreenInfo()
        if not k.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            raise OSError("Could not read the terminal screen.")
        cols = min(500, info.window.right - info.window.left + 1)
        rows = min(160, info.window.bottom - info.window.top + 1)
        if cols < 1 or rows < 1:
            raise ValueError("Terminal screen is empty.")
        cells = (CharInfo * (cols * rows))()
        region = Rect(
            info.window.left,
            info.window.top,
            info.window.left + cols - 1,
            info.window.top + rows - 1,
        )
        if not k.ReadConsoleOutputW(
            handle, cells, Coord(cols, rows), Coord(0, 0), ctypes.byref(region)
        ):
            raise OSError("Could not copy the terminal screen.")
        lines = []
        for row in range(rows):
            line = "".join(cells[row * cols + col].char.unicode or " " for col in range(cols))
            line = line.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
            lines.append(line.rstrip())
        return {"ok": True, "text": "\n".join(lines).rstrip(), "cols": cols, "rows": rows}
    finally:
        k.CloseHandle(handle)


def _write(k: Any, handle: Any, text: str) -> None:
    encoded = text.encode("utf-16-le")
    # WCHAR events carry UTF-16 units, including surrogate pairs for emoji.
    units = [chr(int.from_bytes(encoded[i : i + 2], "little")) for i in range(0, len(encoded), 2)]
    records = (InputRecord * (2 * len(units)))()
    for index, char in enumerate(units):
        vk = 0x0D if char == "\r" else 0
        scan = 0x1C if vk else 0  # Main Enter key.
        for offset, down in enumerate((True, False)):
            record = records[2 * index + offset]
            record.type = 1  # KEY_EVENT
            record.event.key = KeyEvent(down, 1, vk, scan, Char(unicode=char), 0)
    written = w.DWORD()
    if not k.WriteConsoleInputW(handle, records, len(records), ctypes.byref(written)):
        raise OSError("Could not write to the original terminal. Check it before sending again.")
    if written.value != len(records):
        raise OSError(
            "Only part of the message reached the terminal. Check it before sending again."
        )


def _finish_paste(k: Any, handle: Any) -> None:
    # Inspect only the queue length; never consume another program's input.
    deadline = time.monotonic() + 3
    while True:
        pending = w.DWORD()
        if not k.GetNumberOfConsoleInputEvents(handle, ctypes.byref(pending)):
            raise OSError("Message was typed but Enter was not sent. Check the original terminal.")
        if not pending.value:
            break
        if time.monotonic() >= deadline:
            raise OSError("Terminal has not accepted the text yet. Check it before sending again.")
        time.sleep(0.02)
    # Codex/Claude can treat Enter immediately after a burst as part of the
    # paste (a newline). Let their paste detection expire before pressing Enter.
    time.sleep(0.35)


def _send(k: Any, text: str) -> dict[str, Any]:
    validate_prompt(text)
    handle = _open(k, "CONIN$", 0xC0000000)
    try:
        _write(k, handle, text)
        _finish_paste(k, handle)
        _write(k, handle, "\r")
        return {"ok": True, "submitted": True}
    finally:
        k.CloseHandle(handle)


def main() -> int:
    k = None
    try:
        request = json.load(sys.stdin)
        if sys.platform != "win32":
            raise ValueError("Direct terminal control is available on Windows.")
        pid, started = int(request["pid"]), float(request["started"])
        if not process_matches(pid, started):
            raise ValueError("This terminal session has ended or changed.")
        operation = request.get("operation")
        if operation not in ("read", "send"):
            raise ValueError("Unknown console operation.")
        k = _api()
        k.FreeConsole()
        if not k.AttachConsole(pid):
            raise OSError("Could not attach to the original terminal. It may have closed.")
        result = _read(k) if operation == "read" else _send(k, str(request.get("text", "")))
        print(json.dumps(result))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    finally:
        if k is not None:
            k.FreeConsole()


if __name__ == "__main__":
    raise SystemExit(main())
