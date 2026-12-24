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
