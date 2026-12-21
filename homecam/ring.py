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
POLL_S = 60               # history refresh (recordings ready, anything missed)
POLL_S_NO_PUSH = 3    # quick history check (last few events) when push isn't working
TWIN_MS = 20_000      # a live alert and Ring's history copy of the same press are this close
RECENT = 5            # how many events the quick history check asks for
GRAB_S = 30           # how long to wait for a picture from live video
DINGS_S = 3               # "is anyone at the door right now?" quick check
DINGS_S_WITH_PUSH = 10    # ...less often when Ring's push notifications are arriving


def _same_kind(a: str, b: str) -> bool:
    return a == b or {a, b} <= {"motion", "person"}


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


class _ToGui(QObject):
    """Runs callables on the GUI thread. The Ring library works on its own thread;
    sounds, pop-ups and pictures must be created on the GUI thread or they fail
    silently, so every signal goes through here."""
    call = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.call.connect(self._run)

    def _run(self, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log(f"Ring: UI update failed: {e}")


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
        self._dings_task = None
        self.push_ok = False          # Ring's push notifications are arriving
        self.push_error = ""          # why push didn't start, if it didn't
        self.last_alert = ""          # how the last press arrived, for Settings
        self.players: set = set()     # Ring live calls running now (RingLivePlayer)
        self._alias: dict[str, str] = {}   # event key -> the key it was merged into
        self._renewed = False         # push registration already renewed this session
        self._thumb_tried: dict[str, float] = {}   # event key -> when a recording picture was tried
        self._thumb_sem = None        # at most 2 recordings downloaded at once for pictures
        self._stopping = False        # stop()/sign_out() called: don't reconnect
        self._failed_since = 0.0      # quick check failing continuously since (time)
        self.last_check = 0.0         # last successful "anyone at the door?" check
        self._seen: set[str] = set()  # presses already alerted (stays while Ring lists them as active)
        self._gui = _ToGui()          # created on the GUI thread

    # ---- plumbing ------------------------------------------------------------------
    def _ui(self, signal, *args) -> None:
        """Emit a signal on the GUI thread (safe from the Ring thread)."""
        self._gui.call.emit(lambda: signal.emit(*args))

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
        """Ring renews its token as it goes: keep the newest one (written safely, so a
        crash mid-write can't leave a broken file)."""
        if not token:
            return
        try:
            p = _token_path()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(token), encoding="utf-8")
            tmp.replace(p)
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
        self._stopping = False
        if self.has_token and self.cfg.get("ring_enabled", True):
            self.state.emit("busy", "Connecting to Ring…")
            self._submit(self._connect_saved())

    def sign_in(self, email: str, password: str, code: str = "") -> None:
        self.state.emit("busy", "Signing in to Ring…")
        self._submit(self._sign_in(email, password, code))

    def sign_out(self) -> None:
        self._stopping = True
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
        self._stopping = True
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result(timeout=5)
        except Exception:
            pass

    def alert_status(self) -> str:
        if not self.signed_in:
            return "—"
        how = "Ring push notifications" if self.push_ok else f"quick check every {DINGS_S} s"
        ago = f", last checked {int(time.time() - self.last_check)} s ago" if self.last_check else ""
        text = f"Instant alerts via {how}{ago}"
        if self.push_error and not self.push_ok:
            text += f"\nPush notifications didn't start: {self.push_error}"
        if self.last_alert:
            text += f"\nLast press or motion: {self.last_alert}"
        return text

    def device_name(self, serial: str) -> str:
        return (self.devices.get(serial) or {}).get("name") or "Ring doorbell"

    def events_for(self, day: dt.date) -> list[Event]:
        return [e for e in self.events.values() if e.when.date() == day]

    def image(self, key: str) -> bytes | None:
        return self.images.get(key) or self.images.get(self._key(key))

    def fetch_recording(self, ev: Event, out_dir: Path) -> None:
        self._submit(self._recording(ev, out_dir))

    def request_picture(self, key: str) -> None:
        """An event on screen has no picture (from before HomeCam was open, or the alert
        picture didn't come): take one from its Ring recording. GUI thread."""
        ev = self.events.get(key) or self.events.get(self._key(key))
        if ev is None or not self.signed_in or self.image(key):
            return
        if time.time() * 1000 - ev.time_ms < 60_000:
            return  # just happened: the alert is fetching its picture, recording not saved yet
        tried = self._thumb_tried.get(ev.key)
        if tried and time.time() - tried < 300:
            return
        self._thumb_tried[ev.key] = time.time()
        self._submit(self._picture_from_recording(ev))

    def refresh(self) -> None:
        if self.signed_in:
            self._submit(self._poll_once(notify=True))

    # ---- async side -------------------------------------------------------------------
    async def _sign_in(self, email: str, password: str, code: str) -> None:
        from ring_doorbell import AuthenticationError
        from ring_doorbell.exceptions import Requires2FAError
        auth = self._make_auth(None)
        try:
            token = await auth.async_fetch_token(email, password, code or None)
            if isinstance(token, dict):
                self._save_token(token)
        except Requires2FAError:
            await auth.async_close()
            self._ui(self.state, "needs_code", "Ring sent you a verification code by text or email")
            return
        except AuthenticationError as e:
            await auth.async_close()
            self._ui(self.state, "error", f"Ring didn't accept that: {e}")
            return
        except Exception as e:  # noqa: BLE001
            await auth.async_close()
            self._ui(self.state, "error", f"Couldn't reach Ring: {e}")
            return
        self._stopping = False
        await self._open(auth)

    async def _connect_saved(self) -> None:
        try:
            token = json.loads(_token_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._ui(self.state, "signed_out", "Not signed in")
            return
        await self._open(self._make_auth(token), saved=True)

    async def _open(self, auth, saved: bool = False) -> None:
        """Connect. With the saved sign-in, a failure never signs you out on its own:
        no internet yet (e.g. just after Windows starts) or Ring having a moment just
        means trying again; only Ring refusing the sign-in several times over a few
        minutes counts as it having really expired."""
        from ring_doorbell import AuthenticationError, Ring
        refused = 0
        attempt = 0
        while True:
            ring = Ring(auth)
            try:
                await ring.async_update_data()
                break
            except AuthenticationError as e:
                await auth.async_close()
                refused += 1
                log(f"Ring: sign-in refused ({refused}x): {e}")
                if not saved or refused >= 3:
                    if saved:
                        # keep a copy rather than deleting it, and say why
                        try:
                            _token_path().replace(_token_path().with_name("ring_token.expired.json"))
                        except OSError:
                            pass
                    self.signed_in = False
                    self._ui(self.state, "signed_out",
                             "Ring ended this sign-in (for example after a password change or "
                             "removing it under Ring app → Control Center → Authorized Client Devices) "
                             "— please sign in again")
                    return
                wait = 30 * refused
            except Exception as e:  # noqa: BLE001
                await auth.async_close()
                attempt += 1
                wait = min(300, 5 * 2 ** min(attempt - 1, 6))
                if attempt in (1, 2, 5) or attempt % 20 == 0:
                    log(f"Ring: couldn't connect ({attempt}x): {e}")
                if not saved:
                    self._ui(self.state, "error", f"Couldn't connect to Ring: {e}")
                    return
                self._ui(self.state, "busy", f"Can't reach Ring yet (no internet?) — trying again in {wait} s")
            await asyncio.sleep(wait)
            if self._stopping:
                return
            try:
                token = json.loads(_token_path().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._ui(self.state, "signed_out", "Not signed in")
                return
            auth = self._make_auth(token)
        await self._shutdown()
        self.auth, self.ring = auth, ring
        self.devices = {}
        for d in ring.devices().video_devices:
            self.devices[f"{PREFIX}{d.id}"] = {"id": d.id, "name": d.name, "model": d.model,
                                               "subscribed": bool(getattr(d, "has_subscription", False))}
        self.signed_in = True
        self._failed_since = 0.0
        log(f"Ring: signed in, {len(self.devices)} device(s): "
            + ", ".join(f"{v['name']} ({v['model']})" for v in self.devices.values()))
        self._ui(self.devices_changed)
        self._ui(self.state, "signed_in", f"Connected — {len(self.devices)} Ring device(s)")
        await self._poll_once(notify=False)   # history so far: shown, not alerted
        await self._start_listener()
        self._poll_task = asyncio.ensure_future(self._poll_loop())
        self._dings_task = asyncio.ensure_future(self._dings_loop())

    async def _reconnect(self) -> None:
        await self._shutdown()
        self.signed_in = False
        self._ui(self.state, "busy", "Reconnecting to Ring…")
        await self._connect_saved()

    async def _shutdown(self) -> None:
        for task in (self._poll_task, self._dings_task):
            if task is not None:
                task.cancel()
        self._poll_task = self._dings_task = None
        for call in list(getattr(self, "live_calls", {}).values()):
            if call.task is not None:
                call.task.cancel()
                call.task = None
            try:
                await call._close()
            except Exception:
                pass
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
        """Ring's history: in full every minute (recordings ready, anything missed) and,
        while push notifications aren't working, a small check of just the latest few
        events every few seconds. If Ring complains it slows down, then speeds up again."""
        failures = 0
        last_full = time.time()
        while True:
            wait = POLL_S if self.push_ok else POLL_S_NO_PUSH
            if failures:
                wait = max(wait, min(120, POLL_S_NO_PUSH * 2 ** failures))
            await asyncio.sleep(wait)
            full = time.time() - last_full >= POLL_S
            try:
                ok = await self._poll_once(notify=True, limit=50 if full else RECENT)
            except Exception as e:  # noqa: BLE001
                log(f"Ring: history check failed: {e}")
                ok = False
            if full:
                last_full = time.time()
            if ok:
                if failures:
                    log("Ring: history checks are working again")
                failures = 0
            else:
                failures += 1
                if failures in (1, 5) or failures % 50 == 0:
                    log(f"Ring: history check failed {failures}x; slowing down for a bit")

    def _live_twin(self, ev: Event) -> Event | None:
        """The same press already caught live (push / quick check), if any: the
        closest one within a few seconds, and each live alert is matched only once."""
        best = None
        for other in self.events.values():
            if (other.serial == ev.serial and "created_at" not in other.raw
                    and _same_kind(other.category, ev.category)
                    and abs(other.time_ms - ev.time_ms) < TWIN_MS
                    and (best is None or abs(other.time_ms - ev.time_ms) < abs(best.time_ms - ev.time_ms))):
                best = other
        return best

    async def _poll_once(self, notify: bool, limit: int = 50) -> bool:
        fresh: list[Event] = []
        changed = False
        ok = True
        for serial in list(self.devices):
            dev = self._device(serial)
            if dev is None:
                continue
            try:
                history = await dev.async_history(limit=limit)
            except Exception as e:  # noqa: BLE001
                ok = False
                if limit > RECENT:
                    log(f"Ring: couldn't read {self.device_name(serial)} history: {e}")
                continue
            for entry in history or []:
                ev = self._event_from_history(serial, entry)
                if ev is None:
                    continue
                old = self.events.get(ev.key)
                if old is None:
                    twin = self._live_twin(ev)
                    if twin is not None:
                        # already alerted via push/quick check under another id: keep the
                        # history one (its id is what recordings use), carry the snapshot over
                        self.events.pop(twin.key, None)
                        self._alias[twin.key] = ev.key
                        ev.raw["live_key"] = twin.key
                        self.events[ev.key] = ev
                        if twin.key in self.images:
                            self.images[ev.key] = self.images[twin.key]
                            self._ui(self.image_ready, ev.key)
                        changed = True
                        continue
                    self.events[ev.key] = ev
                    fresh.append(ev)
                else:
                    old.raw.update(entry)  # e.g. the recording became ready
        if fresh or changed:
            self._ui(self.events_changed)
            if notify and fresh:
                self._ui(self.new_events, fresh)
                for ev in fresh:
                    late = (time.time() * 1000 - ev.time_ms) / 1000
                    if late < 180:
                        log(f"Ring: {ev.category} found in history ({late:.0f}s late)")
                        self.last_alert = f"{ev.when:%H:%M:%S}, found in Ring's history {late:.0f} s late"
                        if ev.category == "doorbell":
                            self._ui(self.doorbell_pressed, ev.serial)
                        asyncio.ensure_future(self._picture(ev))
        return ok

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

    # events: quick check for presses happening right now -------------------------------
    async def _dings_loop(self) -> None:
        """Ring's list of active dings and motion (what the Ring app shows as "ringing
        now"). Checked every few seconds so a press comes through within seconds even
        if Ring's push notifications aren't reaching this PC."""
        failures = 0
        while True:
            await asyncio.sleep(DINGS_S_WITH_PUSH if self.push_ok else DINGS_S)
            if self.ring is None:
                continue
            try:
                await self.ring.async_update_dings()
                failures = 0
                self.last_check = time.time()
            except Exception as e:  # noqa: BLE001
                failures += 1
                if failures in (1, 10) or failures % 100 == 0:
                    log(f"Ring: quick check failed ({failures}x): {e}")
                if type(e).__name__ == "AuthenticationError" and failures >= 3 and not self._stopping:
                    # Ring wants the sign-in renewed (e.g. after the PC slept): reconnect
                    # with the saved sign-in, which keeps retrying rather than signing out
                    log("Ring: sign-in needs renewing; reconnecting")
                    asyncio.ensure_future(self._reconnect())
                    return
                await asyncio.sleep(min(60, 3 * failures))  # back off if Ring is unhappy
                continue
            now = time.time()
            for d in list(getattr(self.ring, "dings_data", None) or []):
                try:
                    if now >= float(d.get("now", 0)) + float(d.get("expires_in", 0)):
                        continue
                    self._on_ding(d.get("id"), d.get("doorbot_id"), d.get("kind"),
                                  float(d.get("now") or now), d.get("doorbot_description") or "", "quick check")
                except Exception as e:  # noqa: BLE001
                    log(f"Ring: couldn't read an active ding: {e}")

    # events: instant push notifications -----------------------------------------------
    async def _start_listener(self) -> None:
        try:
            from ring_doorbell import RingEventListener
        except Exception as e:  # noqa: BLE001
            self.push_error = f"push component missing ({type(e).__name__}: {e})"[:200]
            log(f"Ring: push listener unavailable ({e}); using the quick check instead")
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
            import traceback
            self.listener = None
            self.push_error = f"{type(e).__name__}: {e}"[:200]
            log(f"Ring: push notifications didn't start ({type(e).__name__}: {e}); using the quick check "
                f"every {DINGS_S}s instead\n" + "".join(traceback.format_exc().splitlines(True)[-6:]))

    async def _renew_push(self) -> None:
        """Push started but Ring didn't send a press: the saved push registration is
        probably stale. Throw it away and register afresh (once per session)."""
        log("Ring: a press arrived without a push notification; renewing the push registration")
        if self.listener is not None:
            try:
                await self.listener.stop()
            except Exception:
                pass
            self.listener = None
        try:
            _push_path().unlink()
        except OSError:
            pass
        await self._start_listener()

    def _on_push(self, rev) -> None:
        """Called by the listener (on the Ring thread) for each push event."""
        if not self.push_ok:
            self.push_ok = True
            log("Ring: push notifications are arriving")
        if getattr(rev, "is_update", False):
            return
        self._on_ding(rev.id, rev.doorbot_id, rev.kind, float(rev.now or time.time()),
                      getattr(rev, "device_name", ""), "push")

    def _on_ding(self, ding_id, doorbot_id, kind, when: float, device: str, via: str) -> None:
        """A press or motion, from push or the quick check (each counted once)."""
        try:
            serial = f"{PREFIX}{doorbot_id}"
            cat = _category(kind)
            if cat is None or ding_id is None:
                return
            ev = Event(msg_id=str(ding_id), serial=serial, channel=1, time_ms=int(when * 1000),
                       category=cat, title="Doorbell pressed" if cat == "doorbell" else "Motion",
                       detail="", pic="", raw={"id": ding_id, "kind": kind})
            if ev.key in self.events or ev.key in self._seen:
                return
            self._seen.add(ev.key)
            for other in list(self.events.values()):
                # already caught from Ring's history under its own id: same press
                # (only if that history event isn't already matched to another alert)
                if (other.serial == serial and "created_at" in other.raw
                        and other.key not in self._alias.values()
                        and _same_kind(other.category, cat)
                        and abs(other.time_ms - ev.time_ms) < TWIN_MS):
                    self._alias[ev.key] = other.key
                    return
            self.events[ev.key] = ev
            late = max(0.0, time.time() - when)
            log(f"Ring: {kind} at {device or serial} (via {via}, {late:.1f}s after it happened)")
            self.last_alert = (f"{ev.when:%H:%M:%S}, via {'Ring push' if via == 'push' else 'the quick check'}, "
                               f"{late:.0f} s after it happened")
            if cat == "doorbell":
                self._ui(self.doorbell_pressed, serial)
            if via != "push" and not self.push_ok and not self._renewed:
                self._renewed = True
                asyncio.ensure_future(self._renew_push())
            self._ui(self.new_events, [ev])
            self._ui(self.events_changed)
            asyncio.ensure_future(self._picture(ev))
        except Exception as e:  # noqa: BLE001
            log(f"Ring: couldn't handle a ding: {e}")

    def _key(self, key: str) -> str:
        while key in self._alias:
            key = self._alias[key]
        return key

    def _set_image(self, ev: Event, data: bytes, source: str) -> None:
        """Keep the picture under the event's key and any key it was merged into."""
        keys = {ev.key, self._key(ev.key)}
        keys |= {k for k, v in self._alias.items() if self._key(v) == self._key(ev.key)}
        for k in keys:
            self.images[k] = data
        log(f"Ring: picture for {ev.category} at {ev.when:%H:%M:%S} from {source}")
        for k in keys:
            self._ui(self.image_ready, k)

    async def _picture(self, ev: Event) -> None:
        """The picture for an alert. Ring's snapshot usually arrives first and is shown
        straight away; a frame from live video (who's at the door right now) replaces
        it when it comes in."""
        if self._key(ev.key) in self.images or ev.key in self.images:
            return
        live_done = asyncio.Event()

        async def snap():
            data = await self._snapshot_bytes(ev)
            if data and not live_done.is_set():
                self._set_image(ev, data, "Ring snapshot")

        task = asyncio.ensure_future(snap())
        data = await self._grab_frame(ev.serial)
        if data:
            live_done.set()
            self._set_image(ev, data, "live video")
        else:
            await task

    async def _grab_frame(self, serial: str) -> bytes | None:
        """One picture from live video. It joins the doorbell's shared live call, so if
        the doorbell is already open live anywhere (or the alert is showing it) no
        extra call is made."""
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def got(jpeg):
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(jpeg))

        try:
            from .ring_live import RingLivePlayer
        except Exception as e:  # noqa: BLE001
            log(f"Ring: no live video for the picture ({e})")
            return None
        player = RingLivePlayer(self, serial)
        player.grab_only = True
        player.grab(got)
        player.start()
        try:
            return await asyncio.wait_for(fut, GRAB_S)
        except asyncio.TimeoutError:
            log(f"Ring: no picture from live video within {GRAB_S}s")
            return None
        finally:
            player.stop()

    async def _snapshot_bytes(self, ev: Event) -> bytes | None:
        dev = self._device(ev.serial)
        if dev is None:
            return None
        try:
            return await dev.async_get_snapshot(retries=4, delay=1)
        except Exception as e:  # noqa: BLE001
            log(f"Ring: snapshot failed: {e}")
            return None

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
            self._set_image(ev, data, "Ring snapshot")

    # recordings ------------------------------------------------------------------------
    async def _picture_from_recording(self, ev: Event) -> None:
        if self._thumb_sem is None:
            self._thumb_sem = asyncio.Semaphore(2)
        async with self._thumb_sem:
            if self.image(ev.key):
                return
            dev = self._device(ev.serial)
            if dev is None:
                return
            loop = asyncio.get_running_loop()
            # 1. read just the start of the recording from Ring's server (a few hundred KB)
            try:
                url = await dev.async_recording_url(int(ev.msg_id))
            except Exception as e:  # noqa: BLE001
                log(f"Ring: no recording for the {ev.category} at {ev.when:%d %b %H:%M} yet ({e})")
                return
            if url:
                jpeg = await loop.run_in_executor(None, _frame_from_url, url)
                if jpeg:
                    self._set_image(ev, jpeg, "the start of its recording")
                    return
            # 2. fallback: fetch the clip into memory (never saved to disk), take the frame
            try:
                data = await dev.async_recording_download(int(ev.msg_id), timeout=60)
            except Exception as e:  # noqa: BLE001
                log(f"Ring: no recording for the {ev.category} at {ev.when:%d %b %H:%M} yet ({e})")
                return
            if not data:
                return
            jpeg = await loop.run_in_executor(None, _frame_from_mp4, data)
            del data
            if jpeg:
                self._set_image(ev, jpeg, "its recording")

    async def _recording(self, ev: Event, out_dir: Path) -> None:
        dev = self._device(ev.serial)
        if dev is None:
            self._ui(self.recording_failed, ev, "Ring isn't connected")
            return
        try:
            data = await dev.async_recording_download(int(ev.msg_id), timeout=120)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "404" in msg or "status code is 4" in msg:
                msg = "Ring hasn't finished saving this recording yet — try again in a minute"
            self._ui(self.recording_failed, ev, msg)
            return
        if not data:
            self._ui(self.recording_failed, ev, "Ring has no recording for this event (is Ring Protect active?)")
            return
        path = out_dir / f"ring_{ev.msg_id}.mp4"
        try:
            path.write_bytes(data)
        except OSError as e:
            self._ui(self.recording_failed, ev, f"Couldn't save the recording: {e}")
            return
        self._ui(self.recording_ready, ev, str(path))


def _first_second(container) -> bytes | None:
    from .ring_live import RingLivePlayer
    best = None
    for f in container.decode(container.streams.video[0]):
        best = f
        if f.time is not None and f.time >= 1.0:
            break
    return RingLivePlayer._to_jpeg(best) if best is not None else None


def _frame_from_url(url: str) -> bytes | None:
    """A picture from about a second into a Ring recording, reading only the start of
    the file over the web (FFmpeg asks the server for just the parts it needs)."""
    try:
        import av
        with av.open(url, options={"rw_timeout": "15000000", "timeout": "15000000"}, timeout=20) as c:
            return _first_second(c)
    except Exception as e:  # noqa: BLE001
        log(f"Ring: couldn't read the start of a recording ({type(e).__name__}: {e}); downloading it instead")
        return None


def _frame_from_mp4(data: bytes) -> bytes | None:
    """A picture from about a second into a Ring recording (who's at the door)."""
    import io
    try:
        import av
        with av.open(io.BytesIO(data)) as c:
            return _first_second(c)
    except Exception as e:  # noqa: BLE001
        log(f"Ring: couldn't take a picture from a recording: {e}")
        return None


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
