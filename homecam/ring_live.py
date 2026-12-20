"""Ring live view (stage 2).

Ring only streams live video over WebRTC (like a video call). HomeCam makes the
call with aiortc: it creates an offer asking to receive video and audio, the
Ring library carries it to Ring and passes back Ring's answer and network
candidates, and frames then arrive over WebRTC. They're handed to the same video
surfaces the EZVIZ cameras use, so the grid, camera windows and the PiP all work.

The player has the same interface as LanPlayer (frame / audio / started /
failed, set_muted, start, stop), so tiles and the PiP treat both alike.
"""
from __future__ import annotations

import asyncio
import time
import uuid

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from .config import log

FIRST_FRAME_S = 25     # Ring can take a while to wake the camera and start the call
KEEP_ALIVE_S = 20


class RingLivePlayer(QObject):
    frame = Signal(object)      # QVideoFrame
    audio = Signal(bytes)       # 16 kHz mono signed 16-bit PCM
    started = Signal()
    failed = Signal(str)

    def __init__(self, service, serial: str, max_width: int = 0, parent=None):
        super().__init__(parent)
        self.svc, self.serial, self.max_width = service, serial, max_width
        self.fmt = "webrtc"
        self.muted = True
        self.got_video = False
        self._stopped = False
        self._pc = None
        self._session = str(uuid.uuid4())
        self._busy = False       # a frame is being converted: skip the next rather than queue it
        self._resampler = None
        self._grabs: list = []   # callbacks(jpeg bytes) waiting for the next picture
        self.grab_only = False   # a hidden call made just to take the doorbell picture

    # ---- control (GUI thread) ---------------------------------------------------------
    def start(self) -> None:
        self.svc._submit(self._run())

    def grab(self, callback) -> None:
        """callback(jpeg bytes) with the next frame (called on the Ring thread)."""
        self._grabs.append(callback)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.svc._submit(self._close())

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def _fail(self, why: str) -> None:
        if self._stopped:
            return
        log(f"{self.serial}: Ring live view stopped ({why})")
        self.svc._ui(self.failed, why)
        self.stop()

    # ---- the call (Ring thread) -------------------------------------------------------
    async def _run(self) -> None:
        try:
            from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
            from aiortc.sdp import candidate_from_sdp
        except Exception as e:  # noqa: BLE001
            self._fail(f"live view component missing ({e})")
            return
        dev = self.svc._device(self.serial)
        if dev is None:
            self._fail("Ring isn't connected")
            return
        t0 = time.time()
        self.svc.players.add(self)
        try:
            servers = [RTCIceServer(urls=u) for u in (dev.get_ice_servers() or [])][:3]
        except Exception:
            servers = []
        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=servers or None))
        pc.addTransceiver("video", direction="recvonly")
        pc.addTransceiver("audio", direction="recvonly")

        @pc.on("track")
        def _on_track(track):
            asyncio.ensure_future(self._consume(track))

        @pc.on("connectionstatechange")
        async def _on_state():
            state = pc.connectionState
            if state in ("failed", "closed") and not self._stopped:
                self._fail(f"connection {state}")

        answer = asyncio.get_running_loop().create_future()
        pending: list = []          # candidates that arrive before the answer is applied
        applied = asyncio.Event()

        async def add_candidate(text: str, index: int | None) -> None:
            text = (text or "").strip()
            if not text:
                return
            if text.startswith("a="):
                text = text[2:]
            if text.startswith("candidate:"):
                text = text[len("candidate:"):]
            try:
                cand = candidate_from_sdp(text)
                cand.sdpMLineIndex = int(index or 0)
                await pc.addIceCandidate(cand)
            except Exception as e:  # noqa: BLE001
                log(f"{self.serial}: skipped a Ring network candidate ({e})")

        def on_message(msg) -> None:
            if msg.error_code:
                if not answer.done():
                    answer.set_exception(RuntimeError(msg.error_message or msg.error_code))
                else:
                    self._fail(msg.error_message or str(msg.error_code))
            elif msg.answer and not answer.done():
                answer.set_result(msg.answer)
            elif msg.candidate:
                if applied.is_set():
                    asyncio.ensure_future(add_candidate(msg.candidate, msg.sdp_m_line_index))
                else:
                    pending.append((msg.candidate, msg.sdp_m_line_index))

        try:
            await pc.setLocalDescription(await pc.createOffer())  # gathers our candidates
            await dev.generate_async_webrtc_stream(pc.localDescription.sdp, self._session, on_message,
                                                   keep_alive_timeout=None)
            sdp = await asyncio.wait_for(answer, 20)
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="answer"))
            applied.set()
            for text, idx in pending:
                await add_candidate(text, idx)
            log(f"{self.serial}: Ring live call set up in {time.time() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            self._fail(f"Ring didn't start the live view ({e})")
            return
        # watchdog + keep-alive while viewing
        while not self._stopped:
            await asyncio.sleep(KEEP_ALIVE_S if self.got_video else 1)
            if not self.got_video and time.time() - t0 > FIRST_FRAME_S:
                self._fail("no picture from Ring")
                return
            try:
                await dev.keep_alive_webrtc_stream(self._session)
            except Exception:
                pass

    async def _consume(self, track) -> None:
        loop = asyncio.get_running_loop()
        while not self._stopped:
            try:
                f = await track.recv()
            except Exception:
                if not self._stopped and track.kind == "video":
                    self._fail("stream ended")
                return
            if track.kind == "video":
                if self._grabs:
                    cbs, self._grabs = self._grabs, []
                    jpeg = await loop.run_in_executor(None, self._to_jpeg, f)
                    for cb in cbs:
                        try:
                            cb(jpeg)
                        except Exception:
                            pass
                    if self.grab_only:
                        self.stop()
                        return
                if self.grab_only:
                    continue
                if self._busy:
                    continue  # still drawing the last one: stay live, skip this frame
                self._busy = True
                try:
                    vf = await loop.run_in_executor(None, self._to_frame, f)
                finally:
                    self._busy = False
                if vf is not None and not self._stopped:
                    if not self.got_video:
                        self.got_video = True
                        self.svc._ui(self.started)
                    self.svc._ui(self.frame, vf)
            elif track.kind == "audio" and not self.muted:
                try:
                    import av
                    if self._resampler is None:
                        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                    for out in self._resampler.resample(f):
                        self.svc._ui(self.audio, bytes(out.planes[0])[: out.samples * 2])
                except Exception:
                    pass

    @staticmethod
    def _to_jpeg(f) -> bytes | None:
        try:
            from PySide6.QtCore import QBuffer, QByteArray, QIODevice
            w, h = f.width, f.height
            if w > 1280:
                h, w = max(2, int(h * 1280 / w) // 2 * 2), 1280
            rgb = f.reformat(width=w, height=h, format="rgb24")
            plane = rgb.planes[0]
            img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB888).copy()
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.WriteOnly)
            img.save(buf, "JPEG", 85)
            buf.close()
            return bytes(ba) or None
        except Exception as e:  # noqa: BLE001
            log(f"couldn't make a picture from Ring video: {e}")
            return None

    def _to_frame(self, f):
        try:
            from PySide6.QtMultimedia import QVideoFrame
            w, h = f.width, f.height
            if self.max_width and w > self.max_width:
                h = max(2, int(h * self.max_width / w) // 2 * 2)
                w = self.max_width
            rgb = f.reformat(width=w, height=h, format="rgb24")
            plane = rgb.planes[0]
            img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB888).copy()
            return QVideoFrame(img)
        except Exception as e:  # noqa: BLE001
            log(f"{self.serial}: couldn't draw a Ring frame: {e}")
            return None

    async def _close(self) -> None:
        self.svc.players.discard(self)
        for cb in self._grabs:
            try:
                cb(None)
            except Exception:
                pass
        self._grabs = []
        pc, self._pc = self._pc, None
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass
        dev = self.svc._device(self.serial)
        if dev is not None:
            try:
                await dev.close_webrtc_stream(self._session)
            except Exception:
                pass
