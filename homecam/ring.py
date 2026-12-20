"""Ring doorbell support (stage 1: sign-in, events, instant alerts, snapshots,
recordings, and a ding-dong when someone presses the bell).

Uses the open-source python-ring-doorbell library (the one Home Assistant uses;
Ring has no public API for this). The library is asyncio-based, so it runs on its
own event loop in a background thread; results come back to the GUI as Qt signals.

Your Ring password is never saved: only Ring's sign-in token, in
%APPDATA%\\HomeCam\\ring_token.json (like the EZVIZ token).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from .backend import Event
from .config import data_dir, log

PREFIX = "ring-"          # Ring devices appear in HomeCam as serial "ring-<device id>"
POLL_S = 60               # backup check for events the push listener missed


def is_ring(serial: str) -> bool:
    return str(serial).startswith(PREFIX)


def _token_path() -> Path:
    return data_dir() / "ring_token.json"


def _push_path() -> Path:
    return data_dir() / "ring_push.json"


def _category(kind: str, entry: dict | None = None) -> str | None:
    kind = (kind or "").lower()
    if kind == "ding":
        return "doorbell"
    if kind == "motion":
        cv = (entry or {}).get("cv_properties") or {}
        if cv.get("person_detected") or str(cv.get("detection_type") or "").lower() in ("human", "person"):
            return "person"
        return "motion"
    return None  # live views ("on_demand") and others aren't events


class RingService(QObject):
    state = Signal(str, str)        # kind (signed_in/signed_out/needs_code/error/busy), message
    devices_changed = Signal()
    events_changed = Signal()
    new_events = Signal(list)       # fresh Events for the notifier
    doorbell_pressed = Signal(str)  # serial: play the ding-dong
    image_ready = Signal(str)       # event key
    recording_ready = Signal(object, str)    # Event, local MP4 path
    recording_failed = Signal(object, str)   # Event, reason

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="ring", daemon=True).start()
        self.ring = None
        self.auth = None
        self.listener = None
        self.devices: dict[str, dict] = {}      # serial -> {name, model, id}
        self.events: dict[str, Event] = {}       # event key -> Event
        self.images: dict[str, bytes] = {}       # event key -> JPEG
        self.signed_in = False
        self._poll_task = None

    # ---- plumbing ------------------------------------------------------------------
    def _submit(self, coro) -> None:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def done(f):
            exc = f.exception()
            if exc is not None:
                log(f"Ring: {type(exc).__name__}: {exc}")
        fut.add_done_callback(done)

    def _hardware_id(self) -> str:
        hid = self.cfg.get("ring_hardware_id")
        if not hid:
            hid = str(uuid.uuid4())
            self.cfg.set("ring_hardware_id", hid)
        return hid

    def _save_token(self, token: dict) -> None:
        try:
            _token_path().write_text(json.dumps(token), encoding="utf-8")
        except OSError as e:
            log(f"Ring: couldn't save the sign-in token: {e}")

    def _make_auth(self, token: dict | None):
        from ring_doorbell import Auth
        from ring_doorbell.const import USER_AGENT
        return Auth(USER_AGENT, token, self._save_token, hardware_id=self._hardware_id())

    # ---- public (GUI thread) --------------------------------------------------------
    @property
    def has_token(self) -> bool:
        return _token_path().exists()

    def start(self) -> None:
        """Connect with the saved sign-in, if there is one."""
        if self.has_token and self.cfg.get("ring_enabled", True):
            self.state.emit("busy", "Connecting to Ring…")
            self._submit(self._connect_saved())

    def sign_in(self, email: str, password: str, code: str = "") -> None:
        self.state.emit("busy", "Signing in to Ring…")
        self._submit(self._sign_in(email, password, code))

    def sign_out(self) -> None:
        self._submit(self._shutdown())
        for p in (_token_path(), _push_path()):
            p.unlink(missing_ok=True)
        self.signed_in = False
        self.devices.clear()
        self.events.clear()
        self.devices_changed.emit()
        self.events_changed.emit()
        self.state.emit("signed_out", "Not signed in")

    def stop(self) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result(timeout=5)
        except Exception:
            pass

    def device_name(self, serial: str) -> str:
        return (self.devices.get(serial) or {}).get("name") or "Ring doorbell"

    def events_for(self, day: dt.date) -> list[Event]:
        return [e for e in self.events.values() if e.when.date() == day]

    def image(self, key: str) -> bytes | None:
        return self.images.get(key)

    def fetch_recording(self, ev: Event, out_dir: Path) -> None:
        self._submit(self._recording(ev, out_dir))

    def refresh(self) -> None:
        if self.signed_in:
            self._submit(self._poll_once(notify=True))

    # ---- async side -------------------------------------------------------------------
    async def _sign_in(self, email: str, password: str, code: str) -> None:
        from ring_doorbell import AuthenticationError
        from ring_doorbell.exceptions import Requires2FAError
        auth = self._make_auth(None)
        try:
            await auth.async_fetch_token(email, password, code or None)
        except Requires2FAError:
            await auth.async_close()
            self.state.emit("needs_code", "Ring sent you a verification code by text or email")
            return
        except AuthenticationError as e:
            await auth.async_close()
            self.state.emit("error", f"Ring didn't accept that: {e}")
            return
        except Exception as e:  # noqa: BLE001
            await auth.async_close()
            self.state.emit("error", f"Couldn't reach Ring: {e}")
            return
        await self._open(auth)

    async def _connect_saved(self) -> None:
        try:
            token = json.loads(_token_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state.emit("signed_out", "Not signed in")
            return
        await self._open(self._make_auth(token))

    async def _open(self, auth) -> None:
        from ring_doorbell import AuthenticationError, Ring
        ring = Ring(auth)
        try:
            await ring.async_update_data()
        except AuthenticationError:
            await auth.async_close()
            _token_path().unlink(missing_ok=True)
            self.state.emit("signed_out", "Your Ring sign-in has expired — please sign in again")
            return
        except Exception as e:  # noqa: BLE001
            await auth.async_close()
            self.state.emit("error", f"Couldn't connect to Ring: {e}")
            return
        await self._shutdown()
        self.auth, self.ring = auth, ring
        self.devices = {}
        for d in ring.devices().video_devices:
            self.devices[f"{PREFIX}{d.id}"] = {"id": d.id, "name": d.name, "model": d.model,
                                               "subscribed": bool(getattr(d, "has_subscription", False))}
        self.signed_in = True
        log(f"Ring: signed in, {len(self.devices)} device(s): "
            + ", ".join(f"{v['name']} ({v['model']})" for v in self.devices.values()))
        self.devices_changed.emit()
        self.state.emit("signed_in", f"Connected — {len(self.devices)} Ring device(s)")
        await self._poll_once(notify=False)   # history so far: shown, not alerted
        await self._start_listener()
        self._poll_task = asyncio.ensure_future(self._poll_loop())

    async def _shutdown(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None
        if self.listener is not None:
            try:
                await self.listener.stop()
            except Exception:
                pass
            self.listener = None
        if self.auth is not None:
            try:
                await self.auth.async_close()
            except Exception:
                pass
        self.auth = self.ring = None

    def _device(self, serial: str):
        info = self.devices.get(serial)
        if not info or self.ring is None:
            return None
        try:
            return self.ring.devices().get_video_device(info["id"])
        except Exception:
            return None

    # events: history (and a backup poll) ----------------------------------------------
    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(POLL_S)
            try:
                await self._poll_once(notify=True)
            except Exception as e:  # noqa: BLE001
                log(f"Ring: history check failed: {e}")

    async def _poll_once(self, notify: bool) -> None:
        fresh: list[Event] = []
        for serial in list(self.devices):
            dev = self._device(serial)
            if dev is None:
                continue
            try:
                history = await dev.async_history(limit=50)
            except Exception as e:  # noqa: BLE001
                log(f"Ring: couldn't read {self.device_name(serial)} history: {e}")
                continue
            for entry in history or []:
                ev = self._event_from_history(serial, entry)
                if ev is None:
                    continue
                old = self.events.get(ev.key)
                if old is None:
                    self.events[ev.key] = ev
                    fresh.append(ev)
                else:
                    old.raw.update(entry)  # e.g. the recording became ready
        if fresh:
            self.events_changed.emit()
            if notify:
                self.new_events.emit(fresh)
                for ev in fresh:
                    if ev.category == "doorbell" and time.time() * 1000 - ev.time_ms < 120_000:
                        self.doorbell_pressed.emit(ev.serial)

    def _event_from_history(self, serial: str, entry: dict) -> Event | None:
        cat = _category(entry.get("kind"), entry)
        when = entry.get("created_at")
        if cat is None or not isinstance(when, dt.datetime):
            return None
        title = "Doorbell pressed" if cat == "doorbell" else ("Person" if cat == "person" else "Motion")
        detail = "Answered" if entry.get("answered") else ""
        return Event(msg_id=str(entry.get("id")), serial=serial, channel=1,
                     time_ms=int(when.timestamp() * 1000), category=cat, title=title,
                     detail=detail, pic="", raw=dict(entry))

    # events: instant push notifications -----------------------------------------------
    async def _start_listener(self) -> None:
        try:
            from ring_doorbell import RingEventListener
        except Exception as e:  # noqa: BLE001
            log(f"Ring: push listener unavailable ({e}); checking every {POLL_S}s instead")
            return
        creds = None
        try:
            creds = json.loads(_push_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

        def save(c):
            try:
                _push_path().write_text(json.dumps(c), encoding="utf-8")
            except OSError:
                pass

        try:
            self.listener = RingEventListener(self.ring, creds, save)
            await self.listener.start()
            self.listener.add_notification_callback(self._on_push)
            log("Ring: listening for doorbell presses and motion")
        except Exception as e:  # noqa: BLE001
            self.listener = None
            log(f"Ring: push listener didn't start ({e}); checking every {POLL_S}s instead")

    def _on_push(self, rev) -> None:
        """Called by the listener (on the Ring thread) for each push event."""
        try:
            if getattr(rev, "is_update", False):
                return
            serial = f"{PREFIX}{rev.doorbot_id}"
            cat = _category(rev.kind)
            if cat is None:
                return
            ev = Event(msg_id=str(rev.id), serial=serial, channel=1, time_ms=int(rev.now * 1000),
                       category=cat, title="Doorbell pressed" if cat == "doorbell" else "Motion",
                       detail="", pic="", raw={"id": rev.id, "kind": rev.kind})
            if ev.key in self.events:
                return
            self.events[ev.key] = ev
            log(f"Ring: {rev.kind} at {rev.device_name}")
            if cat == "doorbell":
                self.doorbell_pressed.emit(serial)
            self.new_events.emit([ev])
            self.events_changed.emit()
            asyncio.ensure_future(self._snapshot(ev))
        except Exception as e:  # noqa: BLE001
            log(f"Ring: couldn't handle a push event: {e}")

    async def _snapshot(self, ev: Event) -> None:
        dev = self._device(ev.serial)
        if dev is None:
            return
        try:
            data = await dev.async_get_snapshot(retries=4, delay=1)
        except Exception as e:  # noqa: BLE001
            log(f"Ring: snapshot failed: {e}")
            return
        if data:
            self.images[ev.key] = data
            self.image_ready.emit(ev.key)

    # recordings ------------------------------------------------------------------------
    async def _recording(self, ev: Event, out_dir: Path) -> None:
        dev = self._device(ev.serial)
        if dev is None:
            self.recording_failed.emit(ev, "Ring isn't connected")
            return
        try:
            data = await dev.async_recording_download(int(ev.msg_id), timeout=120)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "404" in msg or "status code is 4" in msg:
                msg = "Ring hasn't finished saving this recording yet — try again in a minute"
            self.recording_failed.emit(ev, msg)
            return
        if not data:
            self.recording_failed.emit(ev, "Ring has no recording for this event (is Ring Protect active?)")
            return
        path = out_dir / f"ring_{ev.msg_id}.mp4"
        try:
            path.write_bytes(data)
        except OSError as e:
            self.recording_failed.emit(ev, f"Couldn't save the recording: {e}")
            return
        self.recording_ready.emit(ev, str(path))


# ---- the ding-dong ---------------------------------------------------------------------
def chime_path() -> Path:
    """A two-note ding-dong, synthesised once (bell-like tones, our own sound)."""
    from .config import cache_dir
    path = cache_dir() / "dingdong_v1.wav"
    if path.exists():
        return path
    import math
    import struct
    import wave
    rate = 22050
    notes = [(659.25, 0.0), (523.25, 0.55)]   # E5 then C5
    length = 2.4
    n = int(rate * length)
    samples = [0.0] * n
    for freq, start in notes:
        s0 = int(start * rate)
        for i in range(s0, n):
            t = (i - s0) / rate
            env = math.exp(-2.6 * t) * min(1.0, t / 0.004)  # quick strike, long decay
            v = (math.sin(2 * math.pi * freq * t)
                 + 0.35 * math.sin(2 * math.pi * freq * 2.0 * t) * math.exp(-1.5 * t)
                 + 0.15 * math.sin(2 * math.pi * freq * 3.01 * t) * math.exp(-3 * t))
            samples[i] += 0.32 * env * v
    peak = max(abs(x) for x in samples) or 1.0
    frames = b"".join(struct.pack("<h", int(32000 * x / peak * 0.9)) for x in samples)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


class Chime(QObject):
    """Plays the ding-dong (QSoundEffect, so it doesn't block anything)."""

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.fx = None

    def play(self, force: bool = False) -> None:
        if not force and not self.cfg.get("ring_chime", True):
            return
        try:
            from PySide6.QtCore import QUrl
            from PySide6.QtMultimedia import QSoundEffect
            if self.fx is None:
                self.fx = QSoundEffect(self)
                self.fx.setSource(QUrl.fromLocalFile(str(chime_path())))
            self.fx.setVolume(max(0.0, min(1.0, int(self.cfg.get("ring_chime_volume", 80)) / 100)))
            self.fx.play()
        except Exception as e:  # noqa: BLE001
            log(f"Couldn't play the doorbell chime: {e}")
