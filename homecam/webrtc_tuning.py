"""Settings for aiortc (Ring live view) that suit a full-HD doorbell.

aiortc's defaults are made for small video:
- its video jitter buffer holds 128 network packets. A full-HD keyframe from a Ring
  doorbell can need more than that, so part of it was thrown away and the picture
  smeared and broke up until the next keyframe (which had the same problem).
- the network socket uses the operating system's default receive buffer (small on
  Windows), so a burst of packets for a big frame could be dropped on arrival.

apply() fixes both, once, before the first call. No Qt here: the build's WebRTC
self-test uses it too.
"""
from __future__ import annotations

import socket

VIDEO_BUFFER_PACKETS = 1024        # must be a power of two
SOCKET_BUFFER_BYTES = 4 * 1024 * 1024

_applied = False


def apply(log=print) -> None:
    global _applied
    if _applied:
        return
    _applied = True
    try:
        from aiortc import rtcrtpreceiver
        from aiortc.jitterbuffer import JitterBuffer

        if not getattr(rtcrtpreceiver.JitterBuffer, "_homecam", False):
            class BigVideoJitterBuffer(JitterBuffer):
                _homecam = True

                def __init__(self, capacity: int, prefetch: int = 0, is_video: bool = False):
                    if is_video:
                        capacity = max(capacity, VIDEO_BUFFER_PACKETS)
                    super().__init__(capacity, prefetch=prefetch, is_video=is_video)

            rtcrtpreceiver.JitterBuffer = BigVideoJitterBuffer
    except Exception as e:  # noqa: BLE001
        log(f"WebRTC: couldn't enlarge the video buffer ({e})")
    try:
        from aioice import ice

        original = ice.StunProtocol.connection_made
        if not getattr(original, "_homecam", False):
            def connection_made(self, transport):
                original(self, transport)
                try:
                    sock = transport.get_extra_info("socket")
                    if sock is not None:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_BYTES)
                except Exception:
                    pass

            connection_made._homecam = True
            ice.StunProtocol.connection_made = connection_made
    except Exception as e:  # noqa: BLE001
        log(f"WebRTC: couldn't enlarge the network buffer ({e})")
