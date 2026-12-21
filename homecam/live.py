"""Live view: camera tiles, the grid, and pop-out windows.

Pop-outs are ordinary Windows windows, so Snap Layouts, Win+Arrow keys,
FancyZones etc. all work on them."""
from __future__ import annotations

import math

from PySide6.QtCore import QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMenu, QMessageBox, QPushButton,
                               QSizePolicy, QStackedLayout, QVBoxLayout, QWidget)

from . import theme
from .backend import Camera, EzvizBackend, port_open
from .config import Config, log
from .workers import CloudProxies, probe_stream, run_async


class NeedsKey(Exception):
    """No camera key saved yet (cloud video is encrypted with it)."""
    def __str__(self) -> str:
        return "NEEDS_KEY"


def unlock_camera(ctx, parent, serial: str, on_done) -> None:
    """One-off: ask EZVIZ for the camera's key (EZVIZ emails/texts a security
    code), ask the user for that code, then save the key so it's never needed
    again. on_done(True/False) runs on the GUI thread."""
    name = ctx.display_name(serial)

    def ask_code(_msg=None):
        code, ok = QInputDialog.getText(
            parent, f"Unlock {name}",
            f"EZVIZ has sent a security code to your email or phone.\n"
            f"Enter it to unlock {name}. HomeCam saves the camera key, so you only do this once.\n\n"
            f"(Or cancel and type the 6-letter code from the camera's sticker in Settings → Cameras.)")
        if not ok or not code.strip():
            on_done(False)
            return
        run_async(lambda: ctx.backend.fetch_cam_key(serial, code.strip()), saved,
                  lambda e: (QMessageBox.warning(parent, "Couldn't unlock", e), on_done(False)))

    def saved(key):
        ctx.cfg.set_code(serial, key)
        on_done(True)

    def first(key):  # EZVIZ gave the key without needing a code
        saved(key)

    def first_failed(err: str):
        if "security code" in err or "code" in err.lower():
            ask_code()
        else:
            QMessageBox.warning(parent, "Couldn't unlock", err)
            on_done(False)

    run_async(lambda: ctx.backend.fetch_cam_key(serial), first, first_failed)


class ClickLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class Placeholder(QWidget):
    """What a tile shows when it isn't playing: a big icon and a short message."""
    clicked = Signal()

    def __init__(self):
        super().__init__()
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("background: #0b0d10;")
        self.ico = QLabel()
        self.ico.setAlignment(Qt.AlignCenter)
        self.ico.setFixedSize(56, 56)
        self.title = QLabel()
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setWordWrap(True)
        self.title.setStyleSheet("font-size: 11pt; font-weight: 600;")
        self.sub = QLabel()
        self.sub.setAlignment(Qt.AlignCenter)
        self.sub.setWordWrap(True)
        self.sub.setStyleSheet(f"color: {theme.MUTED};")
        lay = QVBoxLayout(self)
        lay.addStretch(1)
        lay.addWidget(self.ico, 0, Qt.AlignHCenter)
        lay.addSpacing(6)
        lay.addWidget(self.title)
        lay.addWidget(self.sub)
        lay.addStretch(1)

    def set(self, icon_name: str, title: str, sub: str = "", colour: str = theme.TEXT, round_bg: str = "") -> None:
        self.ico.setText(theme.glyph(icon_name))
        self.ico.setFont(theme.icon_font(22))
        bg = round_bg or "rgba(255,255,255,0.08)"
        self.ico.setStyleSheet(f"color: {colour}; background: {bg}; border-radius: 28px;")
        self.title.setText(title)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class Context:
    """Shared objects handed to every view."""
    def __init__(self, cfg: Config, backend: EzvizBackend, proxies: CloudProxies):
        self.cfg = cfg
        self.backend = backend
        self.proxies = proxies

    def display_name(self, serial: str) -> str:
        if str(serial).startswith("ring-") and getattr(self, "ring", None) is not None:
            return self.cfg.cam(serial).get("nickname") or self.ring.device_name(serial)
        nick = self.cfg.cam(serial).get("nickname")
        cam = self.backend.cameras.get(serial)
        return nick or (cam.name if cam else serial)

    def is_battery(self, cam: Camera) -> bool:
        mode = self.cfg.cam(cam.serial).get("battery_mode", "auto")
        if mode == "yes":
            return True
        if mode == "no":
            return False
        return cam.is_battery

    def _try_lan(self, cam: Camera, stream: str, code: str) -> str:
        """EZVIZ-app-style LAN view (no RTSP needed). Prepares the direct stream and
        returns a 'lan://' marker, or '' to fall back to the cloud. Gives up for this
        session after repeated failures."""
        if not self.cfg.get("ezviz_lan", True):
            return ""
        serial = cam.serial
        bad = self.__dict__.setdefault("_lan_bad", {})
        if bad.get(serial, 0) >= 2:
            return ""
        refresh = bool(self.__dict__.setdefault("_lan_refresh", set()) & {serial})
        try:
            creds, data = self.backend.lan_credentials(serial, refresh=refresh)
            self._lan_refresh.discard(serial)
            if not self.backend.lan_reachable(serial, data):
                log(f"{serial}: LAN address {(data.get('endpoint') or {}).get('host')} not reachable "
                    "(away from home?) — using the cloud")
                return ""
            flag = cam.raw.get("encrypted")
            lan_mode = self.backend.lan_find_mode(serial, stream, flag if isinstance(flag, bool) else None)
            fmt = self.cfg.cam(serial).get("lan_format") or "mpegps"
            self.__dict__.setdefault("_lan_specs", {})[serial] = {
                "cmd": self.backend.lan_command(serial, creds, lan_mode, stream, fmt=fmt),
                "env": self.backend.lan_env(serial), "fmt": fmt}
            log(f"{serial} ({cam.name}): LAN view ({lan_mode}, {stream} stream, {fmt})")
            return f"lan://{serial}"
        except Exception as e:  # noqa: BLE001
            bad[serial] = bad.get(serial, 0) + 1
            log(f"{serial}: LAN view unavailable ({e}) — using the cloud")
            return ""

    def lan_spec(self, serial: str) -> dict | None:
        return self.__dict__.get("_lan_specs", {}).get(serial)

    def lan_failed(self, serial: str, why: str, got_video: bool, fmt: str) -> None:
        """A LAN stream stopped. Never showed a picture with the raw format: switch
        this camera to the converted format. Otherwise count it (two strikes and
        it's the cloud for this session) and get a fresh local key next time."""
        if not got_video and fmt == "mpegps":
            log(f"{serial}: raw LAN stream gave no picture ({why}); switching to the converted format")
            self.cfg.set_cam(serial, {"lan_format": "mpegts"})
            return
        self.__dict__.setdefault("_lan_refresh", set()).add(serial)
        if not got_video:
            bad = self.__dict__.setdefault("_lan_bad", {})
            bad[serial] = bad.get(serial, 0) + 1

    def resolve_url(self, cam: Camera, stream: str) -> tuple[str, str]:
        """Blocking. Returns (kind, url) where kind is 'rtsp', 'lan', 'ring' or 'cloud'."""
        if cam.serial.startswith("ring-"):
            if getattr(self, "ring", None) is None or not self.ring.signed_in:
                raise RuntimeError("Sign in to Ring under Settings → Ring doorbell")
            return "ring", f"ring://{cam.serial}"
        c = self.cfg.cam(cam.serial)
        code = self.cfg.code(cam.serial)
        ip = c.get("rtsp_ip") or cam.local_ip
        port = cam.rtsp_port or 554
        mode = c.get("source", "auto")
        battery = self.is_battery(cam)
        reachable = port_open(ip, port) if (ip and not battery and mode in ("auto", "rtsp")) else False
        want_rtsp = mode == "rtsp" or (mode == "auto" and not battery and bool(code) and reachable)
        if not want_rtsp and (mode == "lan" or (mode == "auto" and not battery)):
            lan = self._try_lan(cam, stream, code)
            if lan:
                return "lan", lan
        if mode == "auto" and not want_rtsp:
            reasons = []
            if battery:
                reasons.append(f"treated as a battery camera (model {cam.category or '?'})")
            if not code:
                reasons.append("no verification code saved")
            if not ip:
                reasons.append("EZVIZ reports no LAN IP")
            elif not battery and not reachable:
                reasons.append(f"RTSP port {port} on {ip} not reachable (RTSP off in the EZVIZ app, or camera on another network)")
            log(f"{cam.serial} ({cam.name}): no RTSP because " + "; ".join(reasons or ["unknown"]))
        if want_rtsp:
            if not code:
                raise RuntimeError("Add this camera's verification code in Settings to use local view.")
            url = c["rtsp_template"].format(user=c.get("rtsp_user") or "admin", code=code, ip=ip,
                                            port=port, stream=stream, channel=c.get("channel", 1))
            return "rtsp", url
        if mode == "lan":
            log(f"{cam.serial}: LAN didn't connect, using the cloud instead")
        channel = int(c.get("channel", 1))
        decode = c.get("cloud_decode", "auto")
        if decode == "auto":
            # EZVIZ tells us whether the camera encrypts its video; trust that over guessing
            flag = cam.raw.get("encrypted")
            if isinstance(flag, bool):
                decode = "auto-decrypt" if flag else "none"
                log(f"{cam.serial}: EZVIZ says video encryption is {'on' if flag else 'off'}")
            else:
                decode = c.get("cloud_decode_detected", "")
        if decode == "auto-decrypt":
            decode = "auto"  # decrypt; let the library detect H.264/H.265 using the key
        if decode:
            if decode != "none" and not code:
                raise NeedsKey()
            return "cloud", self.proxies.acquire(cam.serial, channel, decode)
        # first time: see whether the video is encrypted at all
        url = self.proxies.acquire(cam.serial, channel, "none")
        ok, why = probe_stream(url)
        log(f"{cam.serial}: plain cloud stream probe -> {'ok' if ok else why}")
        if ok:
            self.cfg.set_cam(cam.serial, {"cloud_decode_detected": "none"})
            return "cloud", url
        self.proxies.force_release(cam.serial)
        if not code:
            raise NeedsKey()
        # encrypted: these EZVIZ models stream H.264; don't let the library guess H.265
        self.cfg.set_cam(cam.serial, {"cloud_decode_detected": "h264"})
        return "cloud", self.proxies.acquire(cam.serial, channel, "h264")


VIEW_MODES = (("stretch", "Stretch to fill the window"),
              ("fill", "Fill the window (crop the edges)"),
              ("fit", "Fit the whole picture (black bars)"))


class CameraTile(QFrame):
    popout_requested = Signal(str)
    pip_requested = Signal(str)
    state_changed = Signal()

    def __init__(self, ctx: Context, cam: Camera, stream: str = "sub", in_popout: bool = False):
        super().__init__()
        self.ctx, self.cam, self.stream, self.in_popout = ctx, cam, stream, in_popout
        self.kind = ""
        self._gen = 0
        self._playing = False
        self._wanted = False
        self.setObjectName("tile")
        self.setStyleSheet(f"QFrame#tile {{ background: {theme.PANEL}; border: 1px solid {theme.BORDER}; border-radius: 12px; }}")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(260, 180)

        # header ---------------------------------------------------------
        self.dot = QLabel()
        self.dot.setFixedSize(8, 8)
        self.title = QLabel()
        self.title.setStyleSheet("font-weight: 600; font-size: 10.5pt;")
        self.src_pill = QLabel()
        self.bat_pill = QLabel()
        for pl in (self.src_pill, self.bat_pill):
            pl.hide()
        self.btn_play = theme.text_button("play", "Start", "Start / stop this camera")
        self.btn_mute = theme.text_button("mute", "Sound off", "Turn the sound on or off")
        self.btn_pip = theme.text_button("pip", "PiP", "Picture-in-picture: a small floating window on top")
        self.btn_pop = theme.text_button("popout", "Window", "Open in its own window (works with Windows Snap)")
        self.btn_fix = theme.text_button("more", "More", "More options")
        # camera windows: how the picture fills the window, and full screen
        self.btn_view = theme.text_button("fullscreen", "Stretch", "How the picture fills the window")
        self.view_menu = QMenu(self)
        self._view_acts = {}
        for key, label in VIEW_MODES:
            act = self.view_menu.addAction(label, lambda k=key: self.set_view(k))
            act.setCheckable(True)
            self._view_acts[key] = act
        self.btn_view.setMenu(self.view_menu)
        self.btn_full = theme.text_button("fullscreen", "Full screen", "Full screen (F11 · Esc to leave)")
        self.btn_full.clicked.connect(self._toggle_window_full)
        for b in (self.btn_view, self.btn_full):
            b.setVisible(in_popout)
        self.fix_menu = QMenu(self)
        self.fix_menu.addAction("Picture-in-picture (small floating window)",
                                lambda: self.pip_requested.emit(self.cam.serial))
        if not in_popout:
            self.fix_menu.addAction("Open in its own window", lambda: self.popout_requested.emit(self.cam.serial))
        self.fix_menu.addSeparator()
        dec = self.fix_menu.addMenu("Picture looks wrong? Video decoding")
        for label, mode in (("Automatic", "auto"), ("Not encrypted", "none"), ("Encrypted H.264", "h264"),
                            ("Encrypted H.265", "hevc"), ("Encrypted H.264 (alt.)", "h264-encrypted-header"),
                            ("Encrypted H.265 (alt.)", "hevc-encrypted-header")):
            act = dec.addAction(label)
            act.triggered.connect(lambda _=False, m=mode: self.set_decode(m))
        self.btn_fix.setMenu(self.fix_menu)
        head = QHBoxLayout()
        head.setContentsMargins(14, 8, 8, 8)
        head.setSpacing(6)
        head.addWidget(self.dot)
        head.addSpacing(2)
        head.addWidget(self.title, 1)
        head.addWidget(self.bat_pill)
        head.addWidget(self.src_pill)
        head.addSpacing(4)
        head.addWidget(self.btn_play)
        head.addWidget(self.btn_mute)
        head.addWidget(self.btn_pip)
        head.addWidget(self.btn_pop)
        head.addWidget(self.btn_view)
        head.addWidget(self.btn_full)
        head.addWidget(self.btn_fix)
        self.btn_pop.setVisible(not in_popout)

        # body -------------------------------------------------------------
        self.video = QVideoWidget()
        self.video.setAspectRatioMode(Qt.KeepAspectRatio)
        if in_popout:
            QTimer.singleShot(0, lambda: self.set_view(self.ctx.cfg.get("window_view", "stretch"), save=False))
        self.video.setStyleSheet("background: black;")
        self.msg = Placeholder()
        self.msg.clicked.connect(self._placeholder_clicked)
        self.body = QStackedLayout()
        self.body.addWidget(self.msg)
        self.body.addWidget(self.video)
        bodyw = QWidget()
        bodyw.setLayout(self.body)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(1, 0, 1, 1)
        lay.setSpacing(0)
        lay.addLayout(head)
        lay.addWidget(bodyw, 1)

        # player -------------------------------------------------------------
        self.player = None      # created when a stream starts, freed when it stops (saves memory)
        self.audio = None
        self.lanp = None        # LAN cameras: HomeCam's own low-latency decoder
        self.lan_audio = None
        self._muted = True

        self.retry_timer = QTimer(self, singleShot=True)
        self.retry_timer.timeout.connect(self.start)
        self.battery_timer = QTimer(self, singleShot=True)
        self.battery_timer.timeout.connect(self._battery_timeout)

        self.btn_play.clicked.connect(self.toggle)
        self.btn_mute.clicked.connect(self.toggle_mute)
        self.btn_pop.clicked.connect(lambda: self.popout_requested.emit(self.cam.serial))
        self.btn_pip.clicked.connect(lambda: self.pip_requested.emit(self.cam.serial))
        self.update_camera(cam)

    # ---- state -------------------------------------------------------------
    def update_camera(self, cam: Camera) -> None:
        self.cam = cam
        self.title.setText(self.ctx.display_name(cam.serial))
        self.dot.setStyleSheet(f"background: {theme.OK if cam.online else theme.DANGER}; border-radius: 4px;")
        self.dot.setToolTip("Online" if cam.online else "Offline")
        if self.ctx.is_battery(cam):
            lvl = cam.battery
            col = theme.DANGER if (lvl is not None and lvl < 20) else theme.PANEL3
            self.bat_pill.setText(f"{lvl}%" if lvl is not None else "Battery")
            self.bat_pill.setStyleSheet(theme.pill("", col, theme.TEXT))
            self.bat_pill.setToolTip("Battery camera")
            self.bat_pill.show()
        else:
            self.bat_pill.hide()
        if self.kind:
            lan = self.kind in ("rtsp", "lan")
            ring = self.kind == "ring"
            self.src_pill.setText("Ring" if ring else ("LAN" if lan else "Cloud"))
            self.src_pill.setStyleSheet(theme.pill("", "#1d3b2f" if lan else theme.ACCENT_SOFT,
                                                   theme.OK if lan else "#a9c1ff"))
            self.src_pill.setToolTip("Ring live view" if ring else
                                     ("Streaming directly over your home network" if lan
                                      else "Streaming through the EZVIZ cloud"))
            self.src_pill.show()
        else:
            self.src_pill.hide()
        if not self._playing and not self._wanted:
            self._show_idle()

    def _show_idle(self) -> None:
        if not self.cam.online:
            self.msg.set("warning", "Camera is offline", "Check its power and Wi-Fi", theme.DANGER)
        elif self.ctx.is_battery(self.cam) and not self.in_popout:
            mins = self.ctx.cfg.get("battery_view_minutes", 2)
            self.msg.set("play", "Click to wake and view", f"Battery camera · stops after {mins} min to save battery",
                         "white", theme.ACCENT)
        else:
            self.msg.set("play", "Click to start", "", "white", theme.ACCENT)
        self.body.setCurrentWidget(self.msg)
        theme.set_button(self.btn_play, "play", "Start")

    def _message(self, text: str, icon_name: str = "info", colour: str = theme.TEXT) -> None:
        title, _, sub = text.partition("\n")
        self.msg.set(icon_name, title, sub.strip(), colour)
        self.body.setCurrentWidget(self.msg)

    # ---- control -------------------------------------------------------------
    def autostart(self) -> None:
        """Start unless it's a battery camera in the grid (those wait for a click)."""
        if self.cam.online and (self.in_popout or not self.ctx.is_battery(self.cam)):
            self.start()

    def start(self) -> None:
        if self._wanted:
            return
        self._wanted = True
        self._gen += 1
        gen = self._gen
        theme.set_button(self.btn_play, "stop", "Stop")
        self._message("Connecting…", "refresh")
        self.state_changed.emit()
        cam, stream = self.cam, self.stream
        run_async(lambda: self.ctx.resolve_url(cam, stream),
                  lambda res: self._got_url(gen, res),
                  lambda err: self._failed(gen, err))

    def _got_url(self, gen: int, res) -> None:
        kind, url = res
        if gen != self._gen or not self._wanted:
            if kind in ("cloud", "lan"):
                self.ctx.proxies.release(self.cam.serial)
            return
        self.kind = kind
        safe = url.split("@")[-1] if kind == "rtsp" else url
        log(f"{self.cam.serial} ({self.cam.name}): starting {kind} {self.stream} stream -> {safe}")
        self.update_camera(self.cam)
        if kind in ("lan", "ring"):
            self._start_lan()
        else:
            self._make_player()
            self._low_latency()
            self.player.setSource(QUrl(url))
            self.player.play()
        if self.ctx.is_battery(self.cam) and not self.in_popout:
            self.battery_timer.start(int(self.ctx.cfg.get("battery_view_minutes", 2)) * 60_000)

    # ---- LAN: HomeCam's own low-latency decoder ------------------------------------------
    def _start_lan(self) -> None:
        width = 0 if self.in_popout else 1280
        if self.kind == "ring":
            from .ring_live import RingLivePlayer
            p = RingLivePlayer(self.ctx.ring, self.cam.serial, max_width=width, parent=self)
        else:
            from .lanplayer import LanPlayer
            spec = self.ctx.lan_spec(self.cam.serial)
            if not spec:
                self._reconnect("LAN stream not ready — retrying…")
                return
            p = LanPlayer(self.cam.serial, spec["cmd"], spec["env"], spec["fmt"], max_width=width, parent=self)
        p.frame.connect(self._lan_frame)
        p.started.connect(self._lan_started)
        p.failed.connect(lambda why, p=p: self._lan_stopped(p, why))
        p.audio.connect(self._lan_sound)
        p.set_muted(self._muted)
        self.lanp = p
        p.start()

    def _lan_frame(self, vf) -> None:
        if self.lanp is not None:
            self.video.videoSink().setVideoFrame(vf)

    def _lan_started(self) -> None:
        if self._wanted:
            self._playing = True
            self.body.setCurrentWidget(self.video)

    def _lan_sound(self, data: bytes) -> None:
        if self._muted or self.lanp is None:
            return
        if self.lan_audio is None:
            from .lanplayer import LanAudio
            self.lan_audio = LanAudio(self)
        self.lan_audio.push(data)

    def _lan_stopped(self, p, why: str) -> None:
        if p is not self.lanp:
            return
        if p.fmt != "webrtc":
            self.ctx.lan_failed(self.cam.serial, why, p.got_video, p.fmt)
        log(f"{self.cam.serial}: LAN stream stopped ({why})")
        if self._wanted:
            if p.fmt == "webrtc":
                # the doorbell has already been tried several times: don't keep
                # hammering it (each try is a new call that keeps it busy)
                self._reconnect(f"Doorbell: {why}\nTrying again in a minute — or click Retry", delay=60_000)
            else:
                self._reconnect("Reconnecting…", delay=1500)

    def _make_player(self) -> None:
        if self.player is not None:
            return
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setMuted(self._muted)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.errorOccurred.connect(self._on_error)
        self.player.mediaStatusChanged.connect(self._on_status)

    def _drop_player(self) -> None:
        """Release the decoder and its frame buffers completely."""
        lp, self.lanp = getattr(self, "lanp", None), None
        if lp is not None:
            lp.stop()
            lp.deleteLater()
        la, self.lan_audio = getattr(self, "lan_audio", None), None
        if la is not None:
            la.stop()
            la.deleteLater()
        p, a = self.player, self.audio
        self.player = None
        self.audio = None
        if p is None:
            return
        try:
            p.errorOccurred.disconnect()
            p.mediaStatusChanged.disconnect()
        except (RuntimeError, TypeError):
            pass
        p.stop()
        p.setVideoOutput(None)
        p.setSource(QUrl())
        p.deleteLater()
        if a is not None:
            a.deleteLater()

    def _low_latency(self) -> None:
        """Ask Qt's player to keep its buffer minimal (Qt 6.10+)."""
        if not self.ctx.cfg.get("low_latency", True) or self.player is None:
            return
        try:
            from PySide6.QtMultimedia import QPlaybackOptions
            opts = QPlaybackOptions()
            opts.setPlaybackIntent(QPlaybackOptions.PlaybackIntent.LowLatencyStreaming)
            opts.setProbeSize(262144)
            opts.setNetworkTimeout(10000)
            self.player.setPlaybackOptions(opts)
        except Exception:
            pass

    def _failed(self, gen: int, err: str) -> None:
        if gen != self._gen:
            return
        log(f"{self.cam.serial}: could not start: {err}")
        self._wanted = False
        theme.set_button(self.btn_play, "play", "Start")
        if err == "NEEDS_KEY":
            self._message("Click to unlock this camera\nIts video is encrypted — you only need to do this once.", "lock", theme.WARN)
            self._needs_key = True
            return
        self._message(f"Couldn't connect — click to retry\n{err}", "warning", theme.DANGER)

    def stop(self) -> None:
        self._gen += 1
        self.retry_timer.stop()
        self.battery_timer.stop()
        was_cloud = self.kind in ("cloud", "lan") and (self._playing or self._wanted)
        self._wanted = False
        self._playing = False
        self._drop_player()
        if was_cloud:
            self.ctx.proxies.release(self.cam.serial)
        self.kind = ""
        self.update_camera(self.cam)
        self._show_idle()
        self.state_changed.emit()

    def toggle(self) -> None:
        if self._wanted or self._playing:
            self.stop()
        else:
            self._placeholder_clicked()

    def set_decode(self, mode: str) -> None:
        """Cloud video decoding for this camera; 'auto' re-detects next start."""
        vals = {"cloud_decode": mode}
        if mode == "auto":
            vals["cloud_decode_detected"] = ""
        self.ctx.cfg.set_cam(self.cam.serial, vals)
        log(f"{self.cam.serial}: cloud decoding set to {mode}")
        self.ctx.proxies.force_release(self.cam.serial)
        if self.active:
            self.stop()
            self.start()

    def _placeholder_clicked(self) -> None:
        if self._wanted or not self.cam.online:
            return
        if getattr(self, "_needs_key", False):
            self._message("Asking EZVIZ for the camera key…", "lock")
            unlock_camera(self.ctx, self, self.cam.serial, self._unlocked)
            return
        self.start()

    def _unlocked(self, ok: bool) -> None:
        if ok:
            self._needs_key = False
            self.start()
        else:
            self._message("Click to unlock this camera\nIts video is encrypted — you only need to do this once.", "lock", theme.WARN)

    def toggle_mute(self) -> None:
        muted = not self._muted
        self._muted = muted
        if self.audio is not None:
            self.audio.setMuted(muted)
        if self.lanp is not None:
            self.lanp.set_muted(muted)
        if muted and self.lan_audio is not None:
            self.lan_audio.stop()
            self.lan_audio = None
        theme.set_button(self.btn_mute, "mute" if muted else "volume", "Sound off" if muted else "Sound on")

    def _battery_timeout(self) -> None:
        self.stop()

    # ---- player callbacks ------------------------------------------------------
    def _on_status(self, status) -> None:
        if status in (QMediaPlayer.MediaStatus.BufferedMedia, QMediaPlayer.MediaStatus.LoadedMedia,
                      QMediaPlayer.MediaStatus.BufferingMedia):
            if self._wanted:
                self._playing = True
                self.body.setCurrentWidget(self.video)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia and self._wanted:
            self._reconnect("Stream ended — reconnecting…")

    def _on_error(self, _err, text: str = "") -> None:
        log(f"{self.cam.serial}: player error: {text}")
        if self._wanted:
            self._reconnect(f"{text or 'Stream error'} — retrying…")

    def _reconnect(self, text: str, delay: int = 8000) -> None:
        self.stop()
        self._message(text, "refresh")
        if not self.ctx.is_battery(self.cam) or self.in_popout:
            self.retry_timer.start(delay)

    def contextMenuEvent(self, e) -> None:
        self.fix_menu.exec(e.globalPos())

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if getattr(self, "btn_fix", None) is None:  # still being built
            return
        # words on the buttons when there's room; icons only (with tooltips) in small tiles
        compact = self.width() < (700 if self.in_popout else 540)
        for b in (self.btn_play, self.btn_mute, self.btn_pip, self.btn_pop, self.btn_view, self.btn_full,
                  self.btn_fix):
            theme.set_compact(b, compact)

    def set_borderless(self, on: bool) -> None:
        self.setStyleSheet("QFrame#tile { background: black; border: none; border-radius: 0; }" if on else
                           f"QFrame#tile {{ background: {theme.PANEL}; border: 1px solid {theme.BORDER}; "
                           f"border-radius: 12px; }}")

    def set_view(self, key: str, save: bool = True) -> None:
        """Stretch (fill, may widen the picture), fill (crop edges) or fit (black bars)."""
        mode = {"stretch": Qt.IgnoreAspectRatio, "fill": Qt.KeepAspectRatioByExpanding}.get(key, Qt.KeepAspectRatio)
        key = key if key in dict(VIEW_MODES) else "fit"
        self.video.setAspectRatioMode(mode)
        for k, act in self._view_acts.items():
            act.setChecked(k == key)
        theme.set_button(self.btn_view, "fullscreen", {"stretch": "Stretch", "fill": "Fill", "fit": "Fit"}[key])
        self.btn_view.setToolTip("How the picture fills the window")
        if save:
            self.ctx.cfg.set("window_view", key)

    def _toggle_window_full(self) -> None:
        w = self.window()
        w.showNormal() if w.isFullScreen() else w.showFullScreen()

    def mouseDoubleClickEvent(self, e) -> None:
        if not self.in_popout:
            self.popout_requested.emit(self.cam.serial)
        else:
            w = self.window()
            w.showNormal() if w.isFullScreen() else w.showFullScreen()
        super().mouseDoubleClickEvent(e)

    @property
    def active(self) -> bool:
        return self._wanted or self._playing


class CameraWindow(QWidget):
    """A camera in its own normal window (main stream)."""
    closed = Signal(str)
    pip_requested = Signal(str)

    def __init__(self, ctx: Context, cam: Camera):
        super().__init__(None, Qt.Window)
        self.ctx, self.serial = ctx, cam.serial
        self.setWindowTitle(f"{ctx.display_name(cam.serial)} — HomeCam")
        self.setWindowIcon(theme.app_icon())
        self.setObjectName("page")
        self.tile = CameraTile(ctx, cam, stream="main", in_popout=True)
        # the app moves the camera to the PiP and closes this window
        self.tile.pip_requested.connect(lambda serial: self.pip_requested.emit(serial))
        theme.dark_titlebar(self)
        self._save_timer = QTimer(self, singleShot=True, interval=500, timeout=self._remember)
        self._lay = lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(self.tile)
        geo = ctx.cfg.get("popouts", {}).get(cam.serial)
        if geo:
            self.setGeometry(*geo)
        else:
            self.resize(800, 480)
        QShortcut(QKeySequence("F11"), self, activated=self._toggle_full)
        QShortcut(QKeySequence("Esc"), self, activated=self.showNormal)

    def _toggle_full(self) -> None:
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def changeEvent(self, e) -> None:
        super().changeEvent(e)
        # Qt also calls this while the window is being built (e.g. setting its title),
        # before the layout and tile exist: only react once they do
        if getattr(self, "_lay", None) is None or getattr(self, "tile", None) is None:
            return
        # full screen: edge to edge, no margin or rounded border round the picture
        full = self.isFullScreen()
        m = 0 if full else 6
        self._lay.setContentsMargins(m, m, m, m)
        self.tile.set_borderless(full)
        theme.set_button(self.tile.btn_full, "fullscreen", "Exit full screen" if full else "Full screen")

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self.tile.active:
            self.tile.autostart()

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        if getattr(self, "_save_timer", None) is not None:
            self._save_timer.start()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if getattr(self, "_save_timer", None) is not None:
            self._save_timer.start()

    def _remember(self) -> None:
        if self.isVisible() and not self.isFullScreen() and not self.isMinimized():
            g = self.geometry()
            pops = self.ctx.cfg.data.setdefault("popouts", {})
            pops[self.serial] = [g.x(), g.y(), g.width(), g.height()]
            self.ctx.cfg.save()

    def closeEvent(self, e) -> None:
        self.tile.stop()
        self.closed.emit(self.serial)
        super().closeEvent(e)


class LiveView(QWidget):
    popout_requested = Signal(str)
    pip_requested = Signal(str)

    def __init__(self, ctx: Context):
        super().__init__()
        self.ctx = ctx
        self.setObjectName("page")
        self.tiles: dict[str, CameraTile] = {}
        self._was_playing: set[str] = set()

        title = QLabel("Live")
        title.setObjectName("h1")
        self.subtitle = QLabel()
        self.subtitle.setObjectName("sub")
        tcol = QVBoxLayout()
        tcol.setSpacing(0)
        tcol.addWidget(title)
        tcol.addWidget(self.subtitle)
        seg, self.layout_btns = theme.segmented(
            [("auto", "Auto"), ("1", "1"), ("2", "2 × 2"), ("3", "3 × 3")],
            str(self.ctx.cfg.get("grid", "auto")), self.set_grid)
        seg.setToolTip("Grid layout")
        self.btn_all = QPushButton("  Start all")
        theme.set_icon(self.btn_all, "play", px=13)
        self.btn_all.clicked.connect(self.start_all)
        self.btn_none = QPushButton("  Stop all")
        theme.set_icon(self.btn_none, "stop", px=13)
        self.btn_none.clicked.connect(self.stop_all)
        bar = QHBoxLayout()
        bar.addLayout(tcol)
        bar.addStretch(1)
        bar.addWidget(seg)
        bar.addSpacing(10)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_none)

        self.grid = QGridLayout()
        self.grid.setSpacing(14)
        self.empty = QLabel("No cameras yet\nSign in under Settings → Account to see your cameras here.")
        self.empty.setObjectName("sub")
        self.empty.setAlignment(Qt.AlignCenter)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 22, 28, 22)
        lay.addLayout(bar)
        lay.addSpacing(16)
        lay.addLayout(self.grid, 1)
        lay.addWidget(self.empty, 1)
        hint = QLabel("Tip: double-click a camera to open it in its own window — drag it to a screen edge or use "
                      "Win + arrow keys to snap it. F11 for full screen.")
        hint.setObjectName("sub")
        hint.setStyleSheet("font-size: 9pt;")
        lay.addSpacing(8)
        lay.addWidget(hint)
        self._mark_grid()

    def ordered_serials(self) -> list[str]:
        order = self.ctx.cfg.get("camera_order", [])
        cams = self.ctx.backend.cameras
        serials = [s for s in order if s in cams] + sorted(s for s in cams if s not in order)
        return [s for s in serials if not self.ctx.cfg.cam(s).get("hidden")]

    def set_cameras(self, cams: dict[str, Camera]) -> None:
        wanted = self.ordered_serials()
        for serial in list(self.tiles):
            if serial not in wanted:
                t = self.tiles.pop(serial)
                t.stop()
                t.deleteLater()
        for serial in wanted:
            if serial in self.tiles:
                self.tiles[serial].update_camera(cams[serial])
            else:
                c = self.ctx.cfg.cam(serial)
                t = CameraTile(self.ctx, cams[serial], stream=c.get("grid_stream", "sub"))
                t.popout_requested.connect(self.popout_requested)
                t.pip_requested.connect(self.pip_requested)
                t.state_changed.connect(self._update_subtitle)
                self.tiles[serial] = t
                if self.isVisible() and self.ctx.cfg.get("live_autostart", False):
                    t.autostart()
        self._relayout()

    def set_grid(self, key: str) -> None:
        self.ctx.cfg.set("grid", key)
        self._mark_grid()
        self._relayout()

    def _mark_grid(self) -> None:
        cur = str(self.ctx.cfg.get("grid", "auto"))
        for k, b in self.layout_btns.items():
            b.setChecked(k == cur)

    def _update_subtitle(self) -> None:
        cams = [self.ctx.backend.cameras[s] for s in self.ordered_serials() if s in self.ctx.backend.cameras]
        on = sum(1 for c in cams if c.online)
        live = sum(1 for t in self.tiles.values() if t.active)
        txt = f"{len(cams)} camera{'s' if len(cams) != 1 else ''} · {on} online"
        if live:
            txt += f" · {live} playing"
        self.subtitle.setText(txt if cams else "")

    def _relayout(self) -> None:
        self._update_subtitle()
        while self.grid.count():
            self.grid.takeAt(0)
        serials = [s for s in self.ordered_serials() if s in self.tiles]
        self.empty.setVisible(not serials)
        if not serials:
            return
        key = str(self.ctx.cfg.get("grid", "auto"))
        cols = max(1, math.ceil(math.sqrt(len(serials)))) if key == "auto" else int(key)
        shown = serials if key == "auto" else serials[: cols * cols]
        for i, serial in enumerate(serials):
            t = self.tiles[serial]
            if serial in shown:
                self.grid.addWidget(t, i // cols, i % cols)
                t.show()
            else:
                t.hide()
                t.stop()
        rows = math.ceil(len(shown) / cols)
        for r in range(6):
            self.grid.setRowStretch(r, 1 if r < rows else 0)
        for c in range(6):
            self.grid.setColumnStretch(c, 1 if c < cols else 0)

    def start_all(self) -> None:
        for t in self.tiles.values():
            if t.isVisible():
                t.start()

    def stop_all(self) -> None:
        for t in self.tiles.values():
            t.stop()

    def resume(self) -> None:
        """Restart only what you were watching before (or everything if you've
        turned on auto-start in Settings → App)."""
        auto = self.ctx.cfg.get("live_autostart", False)
        for serial, t in self.tiles.items():
            if t.isVisible() and not t.active and (auto or serial in self._was_playing):
                t.autostart()
        self._was_playing = set()

    def pause(self) -> None:
        playing = {s for s, t in self.tiles.items() if t.active}
        if playing:
            self._was_playing = playing
        self.stop_all()
