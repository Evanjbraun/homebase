"""Bring a detected agent's terminal window to the front, like clicking it in the taskbar/Dock.

This only raises a window. It never types, clicks, or sends anything to the terminal.

Windows (verified on Windows 11 + Windows Terminal):
- A helper process attaches to the agent's console and asks for its console window. Under
  Windows Terminal that is a hidden `PseudoConsoleWindow` whose root owner is the exact
  Windows Terminal window hosting the session, so the right window comes up even when
  several are open. (The tab inside that window isn't selected: Windows Terminal has no
  API for that.) The helper is a separate process because attaching would detach the
  server from its own console.
- Classic console windows (conhost) are returned directly.
- Otherwise (VS Code, Cursor, JetBrains: their terminals don't set an owner), walk up the
  process chain to the first ancestor with a visible top-level window, preferring one whose
  title names the session's folder.

macOS:
- Terminal.app and iTerm2: AppleScript selects the exact tab by matching the process's tty.
  macOS asks once for permission ("… wants to control Terminal").
- Other apps (VS Code, Cursor, …): the app is activated (`open -a`), not a specific window.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any

STOP_AT = {"explorer.exe", "launchd", "services.exe", "wininit.exe", "systemd", "init"}


@dataclass
class FocusResult:
    ok: bool
    level: str  # tab | window | app | none
    app: str | None
    message: str

    def public(self) -> dict[str, Any]:
        return asdict(self)


def ancestors(pid: int, psutil_mod: Any = None) -> list[tuple[int, str, str | None]]:
    """[(pid, name, exe)] from the process itself upward, stopping at the desktop shell."""
    if psutil_mod is None:
        import psutil

        psutil_mod = psutil
    out: list[tuple[int, str, str | None]] = []
    try:
        p = psutil_mod.Process(pid)
    except Exception:
        return out
    for _ in range(16):
        try:
            name = p.name()
        except Exception:
            break
        if name.lower() in STOP_AT:
            break
        try:
            exe = p.exe()
        except Exception:
            exe = None
        out.append((p.pid, name, exe))
        try:
            p = p.parent()
        except Exception:
            break
        if p is None:
            break
    return out


def pick_window(cands: list[tuple[int, str]], folder: str | None) -> int | None:
    """Choose among (hwnd, title) in z-order: prefer a title naming the folder."""
    if not cands:
        return None
    if folder:
        # Split on both separators: os.path only knows its own OS's, and a session's
        # folder can be a Windows path seen from macOS/Linux (or WSL) and vice versa.
        name = re.split(r"[\\/]", folder.rstrip("/\\"))[-1].lower()
        if name:
            for hwnd, title in cands:
                if name in title.lower():
                    return hwnd
    return cands[0][0]


def mac_app_from_chain(chain: list[tuple[int, str, str | None]]) -> tuple[str, str] | None:
    """(app bundle path, app name) of the first ancestor that runs from an .app bundle."""
    for _, name, exe in chain:
        if exe and ".app/" in exe:
            path = exe[: exe.index(".app/") + 4]
            return path, os.path.basename(path)[:-4]
        if name in ("Terminal", "iTerm2"):
            return "", name
    return None


def process_matches(pid: int, started_ts: float | None, psutil_mod: Any = None) -> bool:
    """Guard against PID reuse: the live process must have started when the session did."""
    if started_ts is None:
        return True
    if psutil_mod is None:
        import psutil

        psutil_mod = psutil
    try:
        created: float = psutil_mod.Process(pid).create_time()
    except Exception:
        return False
    return abs(created - started_ts) < 2.5


def focus_terminal(
    pid: int, cwd: str | None, started_ts: float | None = None, platform: str = sys.platform
) -> FocusResult:
    if not process_matches(pid, started_ts):
        return FocusResult(False, "none", None, "That session isn't running anymore.")
    if platform == "win32":
        return _focus_windows(pid, cwd)
    if platform == "darwin":
        return _focus_mac(pid, cwd)
    return FocusResult(
        False, "none", None, "Showing the terminal is supported on Windows and macOS."
    )


# ---------------------------------------------------------------- Windows

_CONSOLE_HELPER = r"""
import ctypes, sys
from ctypes import wintypes
k = ctypes.WinDLL("kernel32"); u = ctypes.WinDLL("user32")
k.GetConsoleWindow.restype = wintypes.HWND
u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]; u.GetAncestor.restype = wintypes.HWND
k.FreeConsole()
h = k.GetConsoleWindow() if k.AttachConsole(int(sys.argv[1])) else None
r = u.GetAncestor(h, 3) if h else None  # GA_ROOTOWNER
sys.stdout.write(f"{h or 0} {r or 0}")
"""


def _console_window(pid: int) -> int | None:
    """Root owner of the agent's console window, via a short-lived helper process."""
    try:
        out = subprocess.run(
            [sys.executable, "-c", _CONSOLE_HELPER, str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=0x00000008,  # DETACHED_PROCESS: no console of its own to free
        )
        _, root = (int(x) for x in out.stdout.split())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return root or None


def _focus_windows(pid: int, cwd: str | None) -> FocusResult:
    import ctypes
    from ctypes import wintypes

    import psutil

    u = ctypes.WinDLL("user32")
    k = ctypes.WinDLL("kernel32")
    hwnd_t = wintypes.HWND
    u.IsWindowVisible.argtypes = [hwnd_t]
    u.IsIconic.argtypes = [hwnd_t]
    u.ShowWindow.argtypes = [hwnd_t, ctypes.c_int]
    u.SetForegroundWindow.argtypes = [hwnd_t]
    u.BringWindowToTop.argtypes = [hwnd_t]
    u.GetForegroundWindow.restype = hwnd_t
    u.GetWindow.argtypes = [hwnd_t, ctypes.c_uint]
    u.GetWindow.restype = hwnd_t
    u.GetWindowThreadProcessId.argtypes = [hwnd_t, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowTextW.argtypes = [hwnd_t, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.argtypes = [hwnd_t, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowRect.argtypes = [hwnd_t, ctypes.POINTER(wintypes.RECT)]
    u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]

    def text(fn: Any, h: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        fn(h, buf, 256)
        return buf.value

    def owner_pid(h: int) -> int:
        p = wintypes.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(p))
        return p.value

    def usable(h: int) -> bool:
        r = wintypes.RECT()
        u.GetWindowRect(h, ctypes.byref(r))
        return (
            bool(u.IsWindowVisible(h))
            and text(u.GetClassNameW, h) != "PseudoConsoleWindow"
            and (u.IsIconic(h) or (r.right - r.left > 0 and r.bottom - r.top > 0))
        )

    target = _console_window(pid)
    if target and not usable(target):
        target = None

    if target is None:  # hosts that don't own their console window: VS Code, Cursor, …
        chain = ancestors(pid)
        pids = [p for p, _, _ in chain]
        by_pid: dict[int, list[tuple[int, str]]] = {p: [] for p in pids}
        cb_t = ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd_t, wintypes.LPARAM)

        def collect(h: int, _: int) -> bool:
            op = owner_pid(h)
            if op in by_pid and not u.GetWindow(h, 4) and usable(h):  # 4 = GW_OWNER
                title = text(u.GetWindowTextW, h)
                if title:
                    by_pid[op].append((h, title))
            return True

        u.EnumWindows(cb_t(collect), 0)
        for p in pids:
            target = pick_window(by_pid[p], cwd)
            if target:
                break

    if not target:
        return FocusResult(
            False, "none", None, "Couldn't find a window for this session's terminal."
        )
    try:
        app_name = psutil.Process(owner_pid(target)).name()
    except Exception:
        app_name = None
    app = {"WindowsTerminal.exe": "Windows Terminal", "Code.exe": "VS Code"}.get(
        app_name or "", app_name
    )

    if u.IsIconic(target):
        u.ShowWindow(target, 9)  # SW_RESTORE
    fg = u.GetForegroundWindow()
    if fg != target:
        # Windows only lets the foreground app hand focus over. Sharing the input state
        # of the current foreground window's thread (the browser) makes this call count.
        me = k.GetCurrentThreadId()
        fg_thread = u.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(fg_thread) and fg_thread != me and u.AttachThreadInput(me, fg_thread, True)
        try:
            u.BringWindowToTop(target)
            u.SetForegroundWindow(target)
        finally:
            if attached:
                u.AttachThreadInput(me, fg_thread, False)
        if u.GetForegroundWindow() != target:  # fallback: a synthetic Alt tap unlocks it
            u.keybd_event(0x12, 0, 0, 0)
            u.keybd_event(0x12, 0, 2, 0)
            u.SetForegroundWindow(target)
    if u.GetForegroundWindow() != target:
        blocked = f"Windows blocked the switch. Look for {app or 'it'} flashing in the taskbar."
        return FocusResult(False, "none", app, blocked)
    note = ""
    if app == "Windows Terminal":
        note = " If the window has several tabs, switch to the right one."
    return FocusResult(True, "window", app, f"Brought {app or 'the terminal'} to the front.{note}")


# ---------------------------------------------------------------- macOS

_TERMINAL_SCRIPT = """
on run argv
  set target to item 1 of argv
  tell application id "com.apple.Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if tty of t is target then
          set miniaturized of w to false
          set selected tab of w to t
          set index of w to 1
          activate
          return "tab"
        end if
      end repeat
    end repeat
  end tell
  return "none"
end run
"""

_ITERM_SCRIPT = """
on run argv
  set target to item 1 of argv
  tell application id "com.googlecode.iterm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if tty of s is target then
            select w
            tell t to select
            tell s to select
            activate
            return "tab"
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return "none"
end run
"""


def _osascript(script: str, arg: str) -> tuple[str, str]:
    out = subprocess.run(
        ["osascript", "-e", script, arg], capture_output=True, text=True, timeout=10
    )
    return out.stdout.strip(), out.stderr.strip()


def _focus_mac(pid: int, cwd: str | None) -> FocusResult:
    import psutil

    try:
        tty = psutil.Process(pid).terminal()
    except Exception:
        tty = None
    chain = ancestors(pid)
    if any(name == "tmux" for _, name, _ in chain) or not (found := mac_app_from_chain(chain)):
        return FocusResult(
            False,
            "none",
            None,
            "Couldn't tell which app this terminal is in (sessions inside tmux can't be located).",
        )
    path, app = found
    scripts = {"Terminal": _TERMINAL_SCRIPT, "iTerm2": _ITERM_SCRIPT, "iTerm": _ITERM_SCRIPT}
    script = scripts.get(app)
    if script and tty:
        try:
            res, err = _osascript(script, tty)
        except (OSError, subprocess.TimeoutExpired) as exc:
            res, err = "", str(exc)
        if res == "tab":
            return FocusResult(True, "tab", app, f"Switched to the session's tab in {app}.")
        if "-1743" in err or "not allowed" in err.lower():
            return FocusResult(
                False,
                "none",
                app,
                f"macOS blocked it. Allow control of {app} in System Settings > Privacy & "
                "Security > Automation, then try again.",
            )
    try:
        subprocess.run(["open", "-a", path or app], capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return FocusResult(False, "none", app, f"Couldn't activate {app}: {exc}")
    return FocusResult(True, "app", app, f"Brought {app} to the front.")
