"""System-wide keyboard shortcut (Windows), with no third-party dependency.

Windows refuses to register a shortcut that another program already holds, so
"find a shortcut nobody is using" is simply: try the candidates in order and
keep the first one the system accepts.
"""

from __future__ import annotations

import sys
import threading
from typing import Callable

# Tried in this order when the config says `hotkey = "auto"`. None of them is
# a Windows or VS Code default, and none types a character on an Italian or
# US keyboard layout.
CANDIDATES = [
    "ctrl+alt+space",
    "ctrl+alt+k",
    "ctrl+alt+m",
    "alt+shift+space",
    "ctrl+alt+f12",
]

MODIFIERS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
NAMED_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B,
              "insert": 0x2D, "home": 0x24, "end": 0x23}


def parse(combo: str) -> tuple[int, int]:
    """'ctrl+alt+space' -> (modifier flags, virtual key code)."""
    modifiers, key = 0, None
    for part in combo.lower().replace(" ", "").split("+"):
        if part in MODIFIERS:
            modifiers |= MODIFIERS[part]
        elif key is not None:
            raise ValueError(f"more than one key in shortcut: {combo!r}")
        elif part in NAMED_KEYS:
            key = NAMED_KEYS[part]
        elif len(part) == 1 and part.isalnum():
            key = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            key = 0x70 + int(part[1:]) - 1
        else:
            raise ValueError(f"unknown key {part!r} in shortcut {combo!r}")
    if key is None or not modifiers:
        raise ValueError(f"a shortcut needs a modifier and a key: {combo!r}")
    return modifiers, key


def pretty(combo: str) -> str:
    return "+".join(p.capitalize() for p in combo.lower().split("+"))


def supported() -> bool:
    return sys.platform == "win32"


def free_combos(candidates: list[str] = CANDIDATES) -> list[str]:
    """Which of the candidates no other program currently holds."""
    if not supported():
        return []
    import ctypes

    user32 = ctypes.windll.user32
    free = []
    for combo in candidates:
        modifiers, key = parse(combo)
        if user32.RegisterHotKey(None, 1, modifiers | MOD_NOREPEAT, key):
            user32.UnregisterHotKey(None, 1)
            free.append(combo)
    return free


class HotkeyListener(threading.Thread):
    """Registers the first free shortcut and calls `callback` (from this
    thread) every time it is pressed."""

    def __init__(self, candidates: list[str], callback: Callable[[], None]):
        super().__init__(daemon=True, name="celsus-hotkey")
        self.candidates = candidates
        self.callback = callback
        self.active: str | None = None
        self.ready = threading.Event()
        self._thread_id = 0

    def run(self) -> None:
        if not supported():
            self.ready.set()
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        for combo in self.candidates:
            try:
                modifiers, key = parse(combo)
            except ValueError:
                continue
            if user32.RegisterHotKey(None, 1, modifiers | MOD_NOREPEAT, key):
                self.active = combo
                break
        self.ready.set()
        if self.active is None:
            return
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == WM_HOTKEY:
                self.callback()
        user32.UnregisterHotKey(None, 1)

    def stop(self) -> None:
        if self._thread_id:
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


def already_running() -> bool:
    """True if another Celsus window process holds the single-instance lock."""
    if not supported():
        return False
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # The handle is deliberately never closed: it lives as long as the process.
    kernel32.CreateMutexW(None, False, "Local\\CelsusSearchWindow")
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
