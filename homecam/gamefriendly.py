"""Being a good neighbour to games (and other full-screen apps).

- HomeCam runs at "below normal" priority on Windows, so when the PC is busy (a
  game) Windows gives the game the CPU first and HomeCam takes what's left. The
  camera helper programs HomeCam starts inherit this.
- fullscreen_app(): is a full-screen game or app in front? The PiP then draws fewer
  frames per second.
"""
from __future__ import annotations

import sys
import time

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020

# SHQueryUserNotificationState results
QUNS_BUSY = 2                   # a full-screen app (most borderless games)
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4

_cache = (0.0, False)


def set_priority(lower: bool, log=print) -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        cls = BELOW_NORMAL_PRIORITY_CLASS if lower else NORMAL_PRIORITY_CLASS
        if not k32.SetPriorityClass(k32.GetCurrentProcess(), cls):
            log("couldn't change HomeCam's priority")
    except Exception as e:  # noqa: BLE001
        log(f"couldn't change HomeCam's priority ({e})")


def fullscreen_app() -> bool:
    """True while a full-screen game or app is in front (checked at most every 2 s)."""
    global _cache
    now = time.monotonic()
    if now - _cache[0] < 2:
        return _cache[1]
    busy = False
    if sys.platform.startswith("win"):
        try:
            import ctypes
            state = ctypes.c_int(0)
            if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
                busy = state.value in (QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE)
        except Exception:
            busy = False
    _cache = (now, busy)
    return busy


# ---- click-through windows (the locked PiP) -------------------------------------------
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x2

UNLOCK_KEYS = {             # name -> (label, Windows virtual-key code)
    "caps": ("Caps Lock", 0x14),
    "ctrl": ("Ctrl", 0x11),
    "alt": ("Alt", 0x12),
    "shift": ("Shift", 0x10),
}


def key_held(name: str) -> bool:
    """Is this key held down right now? Only reads the key's state; never sends keys."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        vk = UNLOCK_KEYS.get(name, UNLOCK_KEYS["caps"])[1]
        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:
        return False


def set_click_through(hwnd: int, on: bool) -> bool:
    """Let mouse clicks pass straight through a window (to whatever is underneath)."""
    if not sys.platform.startswith("win") or not hwnd:
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        get = getattr(u32, "GetWindowLongPtrW", u32.GetWindowLongW)
        put = getattr(u32, "SetWindowLongPtrW", u32.SetWindowLongW)
        get.restype = ctypes.c_ssize_t
        get.argtypes = [ctypes.c_void_p, ctypes.c_int]
        put.restype = ctypes.c_ssize_t
        put.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        ex = get(hwnd, GWL_EXSTYLE)
        if on:
            if not ex & WS_EX_LAYERED:
                put(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
                u32.SetLayeredWindowAttributes(ctypes.c_void_p(hwnd), 0, 255, LWA_ALPHA)
                ex |= WS_EX_LAYERED
            put(hwnd, GWL_EXSTYLE, ex | WS_EX_TRANSPARENT)
        else:
            put(hwnd, GWL_EXSTYLE, ex & ~WS_EX_TRANSPARENT)
        return True
    except Exception:
        return False
