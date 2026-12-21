"""Self-test for Ring live view's WebRTC component (run by the release build).

Makes a real WebRTC video call between two connections on this machine and
checks frames arrive and decode. Proves aiortc works with the PyAV version
HomeCam bundles, inside the packaged app. Exit code 0 = OK.
"""
from __future__ import annotations

import asyncio
import fractions
import sys


async def _call(codec: str | None) -> tuple[bool, str]:
    import av
    from aiortc import RTCPeerConnection, VideoStreamTrack
    try:
        from .webrtc_tuning import apply as tune
    except ImportError:
        from homecam.webrtc_tuning import apply as tune
    tune()
    from aiortc import rtcrtpreceiver
    if not getattr(rtcrtpreceiver.JitterBuffer, "_homecam", False):
        return False, "HomeCam's larger video buffer didn't apply"
    from aiortc.rtcrtpsender import RTCRtpSender

    class Pattern(VideoStreamTrack):
        def __init__(self):
            super().__init__()
            self.n = 0

        async def recv(self):
            pts, time_base = await self.next_timestamp()
            frame = av.VideoFrame(width=320, height=240, format="yuv420p")
            for p in frame.planes:
                p.update(bytes([(self.n * 7) % 255]) * (p.line_size * p.height))
            self.n += 1
            frame.pts, frame.time_base = pts, time_base
            return frame

    sender, receiver = RTCPeerConnection(), RTCPeerConnection()
    got: list = []
    done = asyncio.Event()

    @receiver.on("track")
    def on_track(track):
        async def read():
            while len(got) < 10:
                f = await track.recv()
                got.append((f.width, f.height))
            done.set()
        asyncio.ensure_future(read())

    t = sender.addTransceiver(Pattern(), direction="sendonly")
    if codec:
        caps = [c for c in RTCRtpSender.getCapabilities("video").codecs if c.mimeType.lower() == f"video/{codec}"]
        if not caps:
            await sender.close()
            await receiver.close()
            return False, f"{codec} not available"
        t.setCodecPreferences(caps)
    await sender.setLocalDescription(await sender.createOffer())
    await receiver.setRemoteDescription(sender.localDescription)
    await receiver.setLocalDescription(await receiver.createAnswer())
    await sender.setRemoteDescription(receiver.localDescription)
    try:
        await asyncio.wait_for(done.wait(), 30)
        ok, why = True, f"{len(got)} frames decoded, {got[0][0]}x{got[0][1]}"
    except asyncio.TimeoutError:
        ok, why = False, (f"only {len(got)} frames in 30 s (sender {sender.connectionState}/"
                          f"{sender.iceConnectionState}, receiver {receiver.connectionState}/"
                          f"{receiver.iceConnectionState}, frames made {t.sender.track.n if t.sender.track else '?'})")
    finally:
        await sender.close()
        await receiver.close()
    return ok, why


def main() -> int:
    import logging
    import os
    logging.basicConfig(level=logging.DEBUG if os.environ.get("HOMECAM_WEBRTC_DEBUG") else logging.WARNING,
                        format="%(name)s %(levelname)s: %(message)s")
    try:
        import aiortc
        import av
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: WebRTC component missing: {e}")
        return 1
    print(f"aiortc {aiortc.__version__}, PyAV {av.__version__}")
    results = {}
    for codec in ("h264", "vp8"):
        try:
            results[codec] = asyncio.run(_call(codec))
        except Exception as e:  # noqa: BLE001
            results[codec] = (False, f"{type(e).__name__}: {e}")
        print(f"{codec}: {'OK' if results[codec][0] else 'no'} — {results[codec][1]}")
    # a working call with either codec proves the WebRTC stack and PyAV work together
    if any(ok for ok, _ in results.values()):
        print("WEBRTC SELFTEST OK")
        return 0
    print("FAIL: no WebRTC call worked")
    return 1


if __name__ == "__main__":
    sys.exit(main())
