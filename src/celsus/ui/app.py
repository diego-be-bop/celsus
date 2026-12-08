"""The native window around the page: creation, global shortcut, show/hide,
focus and Windows 11 corners."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Callable

from .. import config as cfg
from .. import hotkey
from .backend import THEMES, Api, Backend

WEB = Path(__file__).parent / "web"
TITLE = "Celsus Memory Search"
WIDTH, HEIGHT = 1000, 640


# --------------------------------------------------------------------------- #
# Windows helpers
# --------------------------------------------------------------------------- #

def find_own_window(title: str) -> int:
    """Handle of this process's top-level window with that exact title."""
    if sys.platform != "win32":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    pid, found = ctypes.windll.kernel32.GetCurrentProcessId(), []
    buffer = ctypes.create_unicode_buffer(256)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            user32.GetWindowTextW(hwnd, buffer, 256)
            if buffer.value == title:
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else 0


def set_corners(hwnd: int, rounded: bool) -> None:
    """Windows 11 rounds a borderless window's corners on request."""
    if not hwnd or sys.platform != "win32":
        return
    import ctypes

    preference = ctypes.c_int(2 if rounded else 1)  # DWMWCP_ROUND / DONOTROUND
    try:
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 33, ctypes.byref(preference), ctypes.sizeof(preference))
    except OSError:
        pass  # older Windows: square corners


def bring_to_front(hwnd: int) -> None:
    if not hwnd or sys.platform != "win32":
        return
    import ctypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    foreground = user32.GetForegroundWindow()
    theirs = user32.GetWindowThreadProcessId(foreground, None)
    ours = kernel32.GetCurrentThreadId()
    attached = theirs and theirs != ours and user32.AttachThreadInput(ours, theirs, True)
    user32.ShowWindow(hwnd, 5)          # SW_SHOW
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if attached:
        user32.AttachThreadInput(ours, theirs, False)


# --------------------------------------------------------------------------- #
# Controller
# --------------------------------------------------------------------------- #

class Controller:
    def __init__(self, backend: Backend, window, listener: hotkey.HotkeyListener):
        self.backend = backend
        self.window = window
        self.listener = listener
        self.visible = False
        self.quitting = False
        self.hwnd = 0
        self._lock = threading.Lock()

    def js(self, function: str, payload=None) -> None:
        """Call `celsus.<function>(payload)` in the page without waiting."""
        script = f"window.celsus && celsus.{function}({json.dumps(payload)})"
        try:
            runner = getattr(self.window, "run_js", None) or self.window.evaluate_js
            runner(script)
        except Exception:
            pass  # page not ready yet

    def handle(self) -> int:
        if not self.hwnd:
            self.hwnd = find_own_window(TITLE)
        return self.hwnd

    def apply_theme(self, name: str) -> None:
        set_corners(self.handle(), rounded=name != "desktop")

    def show(self) -> None:
        with self._lock:
            self.window.show()
            bring_to_front(self.handle())
            self.visible = True
        self.js("onShow")

    def hide(self) -> None:
        with self._lock:
            self.window.hide()
            self.visible = False

    def toggle(self) -> None:
        self.hide() if self.visible else self.show()

    def quit(self) -> None:
        self.quitting = True
        self.backend.closing = True
        self.listener.stop()
        self.window.destroy()

    def on_closing(self):
        # Alt+F4 and the like hide the window; only Ctrl+Q really quits.
        if self.quitting:
            return True
        threading.Thread(target=self.hide, daemon=True).start()
        return False


def hotkey_candidates(config: cfg.Config) -> list[str]:
    wanted = (config.hotkey or "auto").strip().lower()
    return hotkey.CANDIDATES if wanted == "auto" else [wanted]


def run(config: cfg.Config, *, hidden: bool = False, watch: bool = True,
        interval: int = 60, theme: str | None = None,
        on_ready: Callable[[Controller], None] | None = None) -> str | None:
    """Open the window and block until the user quits. Returns the shortcut
    that was registered (None if none was free)."""
    import webview

    if theme in THEMES:
        config.theme = theme
    backend = Backend(config, watch=watch, interval=interval)
    holder: dict = {}
    listener = hotkey.HotkeyListener(hotkey_candidates(config),
                                     lambda: holder["c"].toggle())
    listener.start()
    listener.ready.wait(2)
    backend.hotkey = hotkey.pretty(listener.active) if listener.active else None

    window = webview.create_window(
        TITLE, url=str(WEB / "index.html"), js_api=Api(backend),
        width=WIDTH, height=HEIGHT, min_size=(720, 460), frameless=True,
        easy_drag=False, hidden=True, on_top=True, background_color="#0b1d7a",
    )
    controller = Controller(backend, window, listener)
    holder["c"] = controller
    backend.notify = lambda event: controller.js("onEvent", event)
    backend.on_hide = controller.hide
    backend.on_quit = controller.quit
    backend.on_theme = controller.apply_theme
    window.events.closing += controller.on_closing

    def started():
        window.events.loaded.wait(15)
        controller.apply_theme(backend.info()["theme"])
        backend.start()
        if not hidden:
            controller.show()
        if on_ready is not None:
            on_ready(controller)

    print(f"Celsus window running. Shortcut to show or hide it: "
          f"{backend.hotkey or 'none available (set `hotkey` in the config)'}")
    webview.start(started, private_mode=True)
    backend.closing = True
    listener.stop()
    return backend.hotkey
