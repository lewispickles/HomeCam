"""Low-latency player for EZVIZ-style LAN streams.

Qt's media player reads a few seconds ahead before it starts and then plays
everything that far behind for good. For LAN cameras HomeCam instead decodes
the stream itself with PyAV, straight from the EZVIZ library's output pipe,
with buffering switched off, and shows each frame the moment it's decoded. If
decoding ever falls behind real time, frames are skipped (not queued), so the
picture never drifts behind.

Frames are handed to a QVideoSink, so tiles, camera windows and the PiP draw
them exactly as before (Stretch / Fill / Fit still work).
"""
from __future__ import annotations

import subprocess
import threading
import time

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from .backend import CREATE_NO_WINDOW
from .config import log, logs_dir

BEHIND_S = 0.4        # skip drawing frames that are this late (decoder can't keep up)
DECODE_THREADS = 2       # decoder threads per stream (all cores competed with games)
FIRST_FRAME_S = 12    # give up if no picture arrives within this long


class _Pipe:
    """Read-only view of the library's output pipe (a pipe can't seek, so PyAV
    mustn't think it can)."""

    def __init__(self, f):
        self.f = f

    def read(self, n: int = -1) -> bytes:
        return self.f.read(n if n and n > 0 else 65536) or b""


class LanPlayer(QObject):
    frame = Signal(object)      # QVideoFrame (drawn on the GUI thread)
    audio = Signal(bytes)       # 16 kHz mono signed 16-bit PCM
    started = Signal()          # first picture is up
    failed = Signal(str)        # stream stopped or never started (reason)
    _tick = Signal()            # internal: a new picture is waiting

    def __init__(self, serial: str, cmd: list[str], env: dict, fmt: str = "mpegps",
                 max_width: int = 0, parent=None):
        super().__init__(parent)
        self.serial, self.cmd, self.env, self.fmt = serial, cmd, env, fmt
        self.max_width = max_width          # downscale for small tiles (0 = full size)
        self.draw = True                    # False: keep decoding but make no pictures (hidden)
        self.min_interval = 0.0             # seconds between pictures (0 = every frame)
        self._latest = None                 # newest picture, waiting for the GUI thread
        self._posted = False
        self._last_drawn = 0.0
        self._lock = threading.Lock()
        self._tick.connect(self._deliver)
        self.muted = True
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.got_video = False

    # ---- control --------------------------------------------------------------------
    def start(self) -> None:
        logf = open(logs_dir() / f"lan_{self.serial}.log", "a", encoding="utf-8")
        logf.write(f"--- {time.strftime('%H:%M:%S')} LAN stream ({self.fmt})\n")
        logf.flush()
        self._proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=logf, env=self.env,
                                      bufsize=0, creationflags=CREATE_NO_WINDOW)
        self._thread = threading.Thread(target=self._run, name=f"lan-{self.serial}", daemon=True)
        self._thread.start()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        p, self._proc = self._proc, None
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def _watchdog(self) -> None:
        if not self._stop.wait(FIRST_FRAME_S) and not self.got_video:
            log(f"{self.serial}: no LAN picture after {FIRST_FRAME_S}s")
            self._fail("no picture")

    def _fail(self, why: str) -> None:
        if not self._stop.is_set():
            self.stop()
            self.failed.emit(why)

    # ---- decoding (worker thread) ----------------------------------------------------
    def _run(self) -> None:
        try:
            import av
        except Exception as e:  # noqa: BLE001
            self._fail(f"video decoder missing ({e})")
            return
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            container = av.open(_Pipe(proc.stdout), mode="r", format="mpeg" if self.fmt == "mpegps" else "mpegts",
                                options={"fflags": "nobuffer", "flags": "low_delay",
                                         "probesize": "65536", "analyzeduration": "300000"},
                                timeout=15)
        except Exception as e:  # noqa: BLE001
            self._fail(f"couldn't read the stream ({e})")
            return
        try:
            vs = next((s for s in container.streams if s.type == "video"), None)
            aus = next((s for s in container.streams if s.type == "audio"), None)
            if vs is None:
                self._fail("no video in the stream")
                return
            for target in (getattr(vs, "codec_context", None), vs):
                try:  # frame threading would add a frame or more of delay
                    target.thread_type = "SLICE"
                    target.thread_count = DECODE_THREADS   # leave the other cores to the PC
                    break
                except Exception:
                    continue
            resampler = None
            base = None                  # wall-clock minus stream time
            catch_up = False             # behind: skip to the next keyframe
            streams = [vs] + ([aus] if aus is not None else [])
            for packet in container.demux(*streams):
                if self._stop.is_set():
                    break
                if packet.stream is vs:
                    key = bool(getattr(packet, "is_keyframe", False))
                    if catch_up:
                        if not key:
                            continue  # drop until a complete picture arrives
                        catch_up = False
                        base = None   # start the clock again from this keyframe
                    for f in packet.decode():
                        now = time.monotonic()
                        t = float(f.pts * vs.time_base) if f.pts is not None and vs.time_base else None
                        if t is not None:
                            if base is None:
                                base = now - t
                            elif now - (base + t) > BEHIND_S:
                                catch_up = True  # too slow to keep up: jump to the live edge
                                break
                        self._emit_frame(f)
                elif aus is not None and not self.muted:
                    try:
                        if resampler is None:
                            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                        for af in packet.decode():
                            for out in resampler.resample(af):
                                self.audio.emit(bytes(out.planes[0])[: out.samples * 2])
                    except Exception:
                        pass
        except Exception as e:  # noqa: BLE001
            if not self._stop.is_set():
                log(f"{self.serial}: LAN decode stopped: {e}")
        finally:
            try:
                container.close()
            except Exception:
                pass
        self._fail("stream ended")

    def _emit_frame(self, f) -> None:
        if not self.got_video:
            self.got_video = True
            self.started.emit()
        if not self.draw:
            return    # hidden (e.g. a background camera in the PiP): no picture needed
        now = time.monotonic()
        if self.min_interval and now - self._last_drawn < self.min_interval:
            return
        self._last_drawn = now
        from PySide6.QtMultimedia import QVideoFrame
        w, h = f.width, f.height
        if self.max_width and w > self.max_width:
            h = max(2, int(h * self.max_width / w) // 2 * 2)
            w = self.max_width
        rgb = f.reformat(width=w, height=h, format="rgb24")
        plane = rgb.planes[0]
        img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB888).copy()
        self._offer(QVideoFrame(img))

    def _offer(self, vf) -> None:
        """Hand the newest picture to the GUI thread. If it hasn't drawn the last one
        yet (the PC is busy, e.g. a game), replace it rather than queueing another:
        queued pictures used to pile up in memory and make everything stall."""
        with self._lock:
            self._latest = vf
            if self._posted:
                return
            self._posted = True
        self._tick.emit()

    def _deliver(self) -> None:
        with self._lock:
            vf, self._latest = self._latest, None
            self._posted = False
        if vf is not None:
            self.frame.emit(vf)


class LanAudio(QObject):
    """Plays the LAN stream's sound (only while a camera isn't muted)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sink = None
        self.dev = None

    def push(self, data: bytes) -> None:
        if self.sink is None:
            from PySide6.QtMultimedia import QAudioFormat, QAudioSink
            fmt = QAudioFormat()
            fmt.setSampleRate(16000)
            fmt.setChannelCount(1)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            self.sink = QAudioSink(fmt, self)
            self.sink.setBufferSize(16000)  # ~0.5 s
            self.dev = self.sink.start()
        if self.dev is not None:
            self.dev.write(data)

    def stop(self) -> None:
        if self.sink is not None:
            self.sink.stop()
            self.sink.deleteLater()
        self.sink = None
        self.dev = None
