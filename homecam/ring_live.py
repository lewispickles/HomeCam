"""Ring live view.

Ring only streams live video over WebRTC (like a video call). HomeCam makes the
call with aiortc: it creates an offer asking to receive video and audio, the
Ring library carries it to Ring and passes back Ring's answer and network
candidates, and frames then arrive over WebRTC.

One call per doorbell, shared: the grid tile, a camera window, the PiP, the
doorbell alert and the alert's picture all watch the same call. A doorbell only
takes a few live streams at once, so separate calls made the second and third
viewer stall or time out. The call retries by itself if it doesn't connect, and
reconnects if it drops while someone is watching.

RingLivePlayer (one per viewer) has the same interface as LanPlayer (frame /
audio / started / failed, set_muted, start, stop), so tiles and the PiP treat
both alike.
"""
from __future__ import annotations

import asyncio
import time
import uuid

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from .config import log

FIRST_FRAME_S = 30     # Ring can take a while to wake the camera and start the call
ANSWER_S = 20          # Ring's answer to our call
KEEP_ALIVE_S = 20
ATTEMPTS = 4           # tries to connect before telling the viewers it failed
RETRY_S = 3            # pause before the 2nd try (then longer: Ring may still be ending the last call)
LINGER_S = 30          # keep the call after the last viewer leaves: turning it back on is instant
COOLDOWN_S = 4         # after ending a call, give Ring this long before starting another
RECONNECTS = 5         # reconnects after a call that was working drops

BUSY = "the doorbell is still busy with an earlier live view"
BUSY_WAIT_S = 20       # a busy doorbell: wait this long (x try) before trying again

NETWORK_HINT = ("couldn't get through your network to Ring's video servers. If you use a VPN, "
                "let HomeCam bypass it (split tunnelling) or try with it off")


class RingLivePlayer(QObject):
    """One viewer of a doorbell's live video."""
    frame = Signal(object)      # QVideoFrame
    audio = Signal(bytes)       # 16 kHz mono signed 16-bit PCM
    started = Signal()
    failed = Signal(str)
    _tick = Signal()            # internal: a new picture is waiting

    def __init__(self, service, serial: str, max_width: int = 0, parent=None):
        super().__init__(parent)
        self.svc, self.serial, self.max_width = service, serial, max_width
        self.fmt = "webrtc"
        self.muted = True
        self.got_video = False
        self.grab_only = False   # only wants a picture (the doorbell alert's), not video
        self.draw = True         # False: hidden (background PiP camera), no pictures needed
        self.min_interval = 0.0  # seconds between pictures (0 = every frame)
        self._last_drawn = 0.0
        self._latest = None
        self._posted = False
        self._tick.connect(self._deliver)
        self._stopped = False
        self._grabs: list = []   # callbacks(jpeg bytes | None) waiting for the next picture

    # ---- control (GUI thread, or the Ring thread for grab-only viewers) --------------
    def start(self) -> None:
        self.svc._submit(_call_for(self.svc, self.serial).attach(self))

    def grab(self, callback) -> None:
        """callback(jpeg bytes | None) with the next frame (called on the Ring thread)."""
        self._grabs.append(callback)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.svc._submit(_call_for(self.svc, self.serial).detach(self))

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def _offer(self, vf) -> None:
        """Newest picture for the GUI thread; replaces one not drawn yet (no pile-up)."""
        self._latest = vf
        if self._posted:
            return
        self._posted = True
        self._tick.emit()

    def _deliver(self) -> None:
        vf, self._latest = self._latest, None
        self._posted = False
        if vf is not None and not self._stopped:
            self.frame.emit(vf)

    def _fail(self, why: str) -> None:
        if self._stopped:
            return
        self.svc._ui(self.failed, why)
        self.stop()

    # kept for callers that convert frames themselves
    @staticmethod
    def _to_jpeg(f) -> bytes | None:
        return _to_jpeg(f)


def _call_for(svc, serial: str) -> "_RingCall":
    calls = svc.__dict__.setdefault("live_calls", {})
    call = calls.get(serial)
    if call is None:
        call = calls[serial] = _RingCall(svc, serial)
    return call


class _RingCall:
    """The single WebRTC call to one doorbell, shared by every viewer (Ring thread)."""

    def __init__(self, svc, serial: str):
        self.svc, self.serial = svc, serial
        self.views: set[RingLivePlayer] = set()
        self.task: asyncio.Task | None = None
        self._pc = None
        self._session = ""
        self._busy = False
        self._resampler = None
        self._video_at = 0.0        # last video frame (for the watchdog)
        self._linger: asyncio.Task | None = None
        self._gen = 0               # which call the frames belong to (ignore old calls' frames)
        self._closed_at = 0.0       # when the last call was ended
        self._closing: asyncio.Task | None = None

    # ---- viewers ------------------------------------------------------------------------
    async def attach(self, view: RingLivePlayer) -> None:
        if view._stopped:
            return
        self.views.add(view)
        self.svc.players.add(view)
        if self._linger is not None:
            self._linger.cancel()
            self._linger = None
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._run())

    async def detach(self, view: RingLivePlayer) -> None:
        self.views.discard(view)
        self.svc.players.discard(view)
        for cb in view._grabs:
            _safe(cb, None)
        view._grabs = []
        if not self.views and self.task is not None and self._linger is None:
            self._linger = asyncio.ensure_future(self._end_soon())

    async def _end_soon(self) -> None:
        try:
            await asyncio.sleep(LINGER_S)
        except asyncio.CancelledError:
            return
        self._linger = None
        if not self.views and self.task is not None:
            log(f"{self.serial}: nobody watching the doorbell; ending the Ring call")
            task, self.task = self.task, None
            task.cancel()
            await self._close()

    @property
    def lingering(self) -> bool:
        return self._linger is not None and not self._linger.done()

    def _fail_all(self, why: str) -> None:
        log(f"{self.serial}: Ring live view stopped ({why})")
        for v in list(self.views):
            v._fail(why)
            for cb in v._grabs:
                _safe(cb, None)
            v._grabs = []
        self.views.clear()

    # ---- the call -----------------------------------------------------------------------
    async def _run(self) -> None:
        tries = 0
        reconnects = 0
        while self.views:
            # Ring needs a moment to finish ending the previous call before it takes a new one
            if self._closing is not None:
                await asyncio.shield(self._closing)
            wait = self._closed_at + COOLDOWN_S - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if not self.views:
                return
            ok_for, why = await self._session_once()
            await self._close()
            if not self.views:
                return
            if ok_for > 0:
                # it was working and dropped (Ring ends long calls; networks blip)
                reconnects = 0 if ok_for > 120 else reconnects + 1
                if reconnects > RECONNECTS:
                    self._fail_all(f"the live view keeps dropping ({why})")
                    return
                log(f"{self.serial}: Ring live view dropped after {ok_for:.0f}s ({why}); reconnecting")
                tries = 0
                await asyncio.sleep(1)
                continue
            tries += 1
            if tries >= ATTEMPTS:
                self._fail_all(why)
                return
            wait = BUSY_WAIT_S * tries if why == BUSY else RETRY_S * tries
            log(f"{self.serial}: Ring live view didn't connect (try {tries}: {why}); trying again in {wait}s")
            await asyncio.sleep(wait)

    async def _session_once(self) -> tuple[float, str]:
        """One call. Returns (seconds it showed video for, why it ended)."""
        try:
            from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
            from aiortc.sdp import candidate_from_sdp
        except Exception as e:  # noqa: BLE001
            self._fail_all(f"live view component missing ({e})")
            return 0.0, "component missing"
        from .webrtc_tuning import apply as tune
        tune(log)
        dev = self.svc._device(self.serial)
        if dev is None:
            return 0.0, "Ring isn't connected"
        t0 = time.time()
        self._session = str(uuid.uuid4())
        self._gen += 1
        self._video_at = 0.0
        self._resampler = None
        try:
            urls = list(dev.get_ice_servers() or [])
        except Exception:
            urls = []
        servers = [RTCIceServer(urls=u) for u in urls][:4]
        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=servers or None))
        pc.addTransceiver("video", direction="recvonly")
        pc.addTransceiver("audio", direction="recvonly")
        ended = asyncio.get_running_loop().create_future()
        remote_kinds: list[str] = []

        def end(why: str) -> None:
            if not ended.done():
                ended.set_result(why)

        gen = self._gen

        @pc.on("track")
        def _on_track(track):
            asyncio.ensure_future(self._consume(track, end, gen))

        @pc.on("connectionstatechange")
        async def _on_state():
            if pc.connectionState in ("failed", "closed"):
                end(NETWORK_HINT if not self._video_at else f"connection {pc.connectionState}")

        answer = asyncio.get_running_loop().create_future()
        pending: list = []
        applied = asyncio.Event()

        async def add_candidate(text: str, index: int | None) -> None:
            text = (text or "").strip()
            if text.startswith("a="):
                text = text[2:]
            if text.startswith("candidate:"):
                text = text[len("candidate:"):]
            if not text:
                return
            try:
                cand = candidate_from_sdp(text)
                remote_kinds.append(f"{cand.protocol}/{cand.type}")
                cand.sdpMLineIndex = int(index or 0)
                await pc.addIceCandidate(cand)
            except Exception as e:  # noqa: BLE001
                log(f"{self.serial}: skipped a Ring network candidate ({e})")

        def on_message(msg) -> None:
            if msg.error_code:
                if not answer.done():
                    answer.set_exception(RuntimeError(msg.error_message or msg.error_code))
                else:
                    end(msg.error_message or str(msg.error_code))
            elif msg.answer and not answer.done():
                answer.set_result(msg.answer)
            elif msg.candidate:
                if applied.is_set():
                    asyncio.ensure_future(add_candidate(msg.candidate, msg.sdp_m_line_index))
                else:
                    pending.append((msg.candidate, msg.sdp_m_line_index))

        try:
            await pc.setLocalDescription(await pc.createOffer())   # gathers our candidates
            await dev.generate_async_webrtc_stream(pc.localDescription.sdp, self._session, on_message,
                                                   keep_alive_timeout=None)
            sdp = await asyncio.wait_for(answer, ANSWER_S)
            for line in sdp.splitlines():
                if line.startswith("a=candidate:"):
                    try:
                        c = candidate_from_sdp(line[len("a=candidate:"):])
                        remote_kinds.append(f"{c.protocol}/{c.type}")
                    except Exception:
                        pass
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="answer"))
            applied.set()
            for text, idx in pending:
                await add_candidate(text, idx)
            log(f"{self.serial}: Ring live call set up in {time.time() - t0:.1f}s")
        except asyncio.TimeoutError:
            return 0.0, "Ring didn't answer the live view request"
        except Exception as e:  # noqa: BLE001
            return 0.0, f"Ring didn't start the live view ({e})"

        # watch it: first picture, keep-alive, frames stopping
        started_at = 0.0
        kept = time.time()
        while (self.views or self.lingering) and not ended.done():
            await asyncio.wait([ended], timeout=1)
            now = time.time()
            if self._video_at and not started_at:
                started_at = now
                log(f"{self.serial}: Ring live video after {now - t0:.1f}s ({_route(pc)})")
            if not self._video_at and now - t0 > FIRST_FRAME_S:
                kinds = ", ".join(sorted(set(remote_kinds))) or "none"
                ice = getattr(pc, "iceConnectionState", "unknown")
                log(f"{self.serial}: no Ring video in {FIRST_FRAME_S}s; network link {ice}, "
                    f"Ring offered {kinds}")
                # Network fine, Ring answered, but no video: the doorbell's camera is still
                # streaming to an earlier call (one that wasn't ended), so give it time
                end(BUSY if ice in ("completed", "connected", "unknown") else NETWORK_HINT)
                break
            if self._video_at and now - self._video_at > 10:
                end("video stopped")
                break
            if now - kept >= KEEP_ALIVE_S:
                kept = now
                try:
                    await dev.keep_alive_webrtc_stream(self._session)
                except Exception:
                    pass
        why = ended.result() if ended.done() else "nobody watching"
        return ((time.time() - started_at) if started_at else 0.0), why

    async def _consume(self, track, end, gen: int) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                f = await track.recv()
            except Exception:
                if track.kind == "video":
                    end("stream ended")
                return
            if gen != self._gen:
                return   # a frame from a call that has ended
            if track.kind == "video":
                # Show the newest picture: if drawing fell behind, skip the frames
                # waiting in line rather than showing each one late (that was the lag).
                q = getattr(track, "_queue", None)
                try:
                    while q is not None and q.qsize() > 0:
                        newer = q.get_nowait()
                        if newer is None:
                            end("stream ended")
                            return
                        f = newer
                except Exception:
                    pass
            views = [v for v in self.views if not v._stopped]
            if track.kind == "video":
                self._video_at = time.time()
                grabbers = [v for v in views if v._grabs]
                if grabbers:
                    jpeg = await loop.run_in_executor(None, RingLivePlayer._to_jpeg, f)
                    for v in grabbers:
                        cbs, v._grabs = v._grabs, []
                        for cb in cbs:
                            _safe(cb, jpeg)
                        if v.grab_only:
                            v.stop()
                now = time.time()
                for v in views:
                    if not v.grab_only and not v.got_video and not v._stopped:
                        v.got_video = True
                        self.svc._ui(v.started)
                watchers = [v for v in views if not v.grab_only and not v._stopped and v.draw
                            and not (v.min_interval and now - v._last_drawn < v.min_interval)]
                if not watchers or self._busy:
                    continue   # nobody needs this one, or still drawing the last
                self._busy = True
                try:
                    widths = [v.max_width for v in watchers]
                    width = 0 if 0 in widths else max(widths)
                    vf = await loop.run_in_executor(None, _to_frame, f, width, self.serial)
                finally:
                    self._busy = False
                if vf is None:
                    continue
                for v in watchers:
                    if v._stopped:
                        continue
                    v._last_drawn = now
                    v._offer(vf)
            elif track.kind == "audio":
                listeners = [v for v in views if not v.muted and not v.grab_only]
                if not listeners:
                    continue
                try:
                    import av
                    if self._resampler is None:
                        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                    for out in self._resampler.resample(f):
                        pcm = bytes(out.planes[0])[: out.samples * 2]
                        for v in listeners:
                            self.svc._ui(v.audio, pcm)
                except Exception:
                    pass

    async def _close(self) -> None:
        """End the call, telling Ring it's over. Runs to the end even if the caller is
        cancelled, so a call is never left open at Ring's end."""
        pc, self._pc = self._pc, None
        session, self._session = self._session, ""
        self._gen += 1
        if pc is None and not session:
            return
        job = asyncio.ensure_future(_end_call(self.svc, self.serial, pc, session))
        self._closing = job
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            pass
        finally:
            self._closed_at = time.time()
            if self._closing is job:
                self._closing = None


async def _end_call(svc, serial: str, pc, session: str) -> None:
    if session:
        dev = svc._device(serial)
        stream = getattr(dev, "_webrtc_streams", {}).get(session) if dev is not None else None
        # The Ring library just drops the connection; Ring's own apps say "close" first,
        # which ends the call on the doorbell straight away rather than when it times out.
        ws = getattr(stream, "websocket", None)
        if ws is not None and getattr(stream, "session_id", None):
            try:
                import json
                msg = stream.get_session_message("close", {"reason": {"code": 0, "text": ""}})
                await asyncio.wait_for(ws.send(json.dumps(msg)), 3)
            except Exception as e:  # noqa: BLE001
                log(f"{serial}: couldn't tell Ring the live call ended ({e})")
        if dev is not None:
            try:
                await asyncio.wait_for(dev.close_webrtc_stream(session), 8)
            except Exception as e:  # noqa: BLE001
                log(f"{serial}: closing the Ring live call: {e}")
    if pc is not None:
        try:
            await asyncio.wait_for(pc.close(), 5)
        except Exception:
            pass
    log(f"{serial}: Ring live call ended")


def _route(pc) -> str:
    """Which kind of network path the video took (for the log)."""
    try:
        for t in pc.getTransceivers():
            ice = t.receiver.transport.transport
            pair = getattr(ice._connection, "_nominated", {})
            for p in pair.values():
                return f"{p.local_candidate.type} -> {p.remote_candidate.type} over {p.remote_candidate.transport}"
    except Exception:
        pass
    return "route unknown"


def _safe(cb, arg) -> None:
    try:
        cb(arg)
    except Exception:
        pass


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


def _to_frame(f, max_width: int, serial: str):
    try:
        from PySide6.QtMultimedia import QVideoFrame
        w, h = f.width, f.height
        if max_width and w > max_width:
            h = max(2, int(h * max_width / w) // 2 * 2)
            w = max_width
        rgb = f.reformat(width=w, height=h, format="rgb24")
        plane = rgb.planes[0]
        img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB888).copy()
        return QVideoFrame(img)
    except Exception as e:  # noqa: BLE001
        log(f"{serial}: couldn't draw a Ring frame: {e}")
        return None
