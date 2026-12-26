"""Picture-in-picture: one small, borderless, always-on-top window for cameras.

- Hold left-click anywhere on it and drag to move it (to any monitor).
- Drag a corner or edge to resize it.
- Hover to see the buttons. The camera name at the top-left is a drop-down:
  pick another camera to switch to it. Cameras you've switched away from keep
  streaming in the background, so switching back is instant.
- Closing the PiP stops every camera in it.
- Double-click to toggle a bigger size; right-click for more options.

The video is drawn by this widget itself (via a QVideoSink) rather than a
QVideoWidget, so mouse dragging always reaches the window.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QPoint, QRect, QSize, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QImage, QPainter, QPainterPath, QPen
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from . import theme
from .backend import Camera
from .config import log
from .workers import run_async

EDGE = 10          # px from the border that counts as a resize handle
BAR = 36           # height of the hover bar
MIN_SIZE = QSize(220, 130)


class PipStream(QObject):
    """One camera's stream inside the PiP (it keeps running when not shown)."""
    changed = Signal(str)  # serial

    def __init__(self, ctx, cam: Camera, parent=None):
        super().__init__(parent)
        self.ctx, self.cam, self.serial = ctx, cam, cam.serial
        self.frame: QImage | None = None
        self.msg = "Connecting…"
        self.kind = ""
        self._gen = 0
        self.wanted = False
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setMuted(True)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoSink(self.sink)
        self.player.errorOccurred.connect(self._on_error)
        self.player.mediaStatusChanged.connect(self._on_status)
        self.retry = QTimer(self, singleShot=True, interval=6000, timeout=self.start)
        self.lanp = None
        self.lan_audio = None
        self.battery_timer = QTimer(self, singleShot=True, timeout=self._battery_stop)
        self.shown = True          # the camera on show (others run in the background)
        self.width_px = 1280       # make pictures this wide (the PiP's size)
        self.min_interval = 0.0    # seconds between pictures (a full-screen game is in front)
        self._last_frame = 0.0

    def set_view(self, shown: bool, width_px: int, min_interval: float) -> None:
        """Only the camera on show needs pictures, at the PiP's size; background
        cameras keep their stream going but cost almost nothing."""
        self.shown, self.width_px, self.min_interval = shown, width_px, min_interval
        p = self.lanp
        if p is not None:
            p.draw = shown
            p.max_width = width_px
            p.min_interval = min_interval

    def _changed(self) -> None:
        self.changed.emit(self.serial)

    def start(self) -> None:
        self.wanted = True
        self._gen += 1
        gen = self._gen
        self.msg = "Connecting…"
        self._changed()
        cam = self.ctx.backend.cameras.get(self.serial, self.cam)
        stream = self.ctx.cfg.get("pip_stream", "sub")
        run_async(lambda: self.ctx.resolve_url(cam, stream),
                  lambda res: self._got(gen, res), lambda err: self._failed(gen, err))

    def _got(self, gen: int, res) -> None:
        kind, url = res
        if gen != self._gen or not self.wanted:
            if kind in ("cloud", "lan"):
                self.ctx.proxies.release(self.serial)
            return
        self.kind = kind
        if kind in ("lan", "ring"):
            self._start_lan()
            self._changed()
            return
        try:
            from PySide6.QtMultimedia import QPlaybackOptions
            if self.ctx.cfg.get("low_latency", True):
                opts = QPlaybackOptions()
                opts.setPlaybackIntent(QPlaybackOptions.PlaybackIntent.LowLatencyStreaming)
                self.player.setPlaybackOptions(opts)
        except Exception:
            pass
        self.player.setSource(QUrl(url))
        self.player.play()
        if self.ctx.is_battery(self.cam):
            self.battery_timer.start(int(self.ctx.cfg.get("battery_view_minutes", 2)) * 60_000)
        log(f"{self.serial}: PiP started ({kind})")
        self._changed()

    # ---- LAN: HomeCam's own low-latency decoder ------------------------------------------
    def _start_lan(self) -> None:
        if self.kind == "ring":
            from .ring_live import RingLivePlayer
            p = RingLivePlayer(self.ctx.ring, self.serial, max_width=self.width_px, parent=self)
        else:
            from .lanplayer import LanPlayer
            spec = self.ctx.lan_spec(self.serial)
            if not spec:
                self._on_error(None, "LAN stream not ready")
                return
            p = LanPlayer(self.serial, spec["cmd"], spec["env"], spec["fmt"], max_width=self.width_px, parent=self)
        p.draw, p.min_interval = self.shown, self.min_interval
        p.max_width = self.width_px
        p.frame.connect(lambda vf, p=p: self.sink.setVideoFrame(vf) if p is self.lanp else None)
        p.failed.connect(lambda why, p=p: self._lan_stopped(p, why))
        p.audio.connect(self._lan_sound)
        p.set_muted(self.audio.isMuted())
        self.lanp = p
        p.start()
        if self.ctx.is_battery(self.cam):
            self.battery_timer.start(int(self.ctx.cfg.get("battery_view_minutes", 2)) * 60_000)
        log(f"{self.serial}: PiP started (lan)")

    def _lan_sound(self, data: bytes) -> None:
        if self.audio.isMuted() or self.lanp is None:
            return
        if self.lan_audio is None:
            from .lanplayer import LanAudio
            self.lan_audio = LanAudio(self)
        self.lan_audio.push(data)

    def _lan_stopped(self, p, why: str) -> None:
        if p is not self.lanp:
            return
        if p.fmt != "webrtc":
            self.ctx.lan_failed(self.serial, why, p.got_video, p.fmt)
        if self.wanted:
            self.stop()
            if p.fmt == "webrtc":
                self.msg = f"Doorbell: {why} — trying again in a minute"
                self._changed()
                self.retry.start(60_000)
            else:
                self.msg = "Reconnecting…"
                self._changed()
                self.retry.start(1500)

    def set_muted(self, muted: bool) -> None:
        self.audio.setMuted(muted)
        if self.lanp is not None:
            self.lanp.set_muted(muted)
        if muted and self.lan_audio is not None:
            self.lan_audio.stop()
            self.lan_audio = None

    def _failed(self, gen: int, err: str) -> None:
        if gen != self._gen:
            return
        self.wanted = False
        self.msg = ("Unlock this camera in the main window first" if err == "NEEDS_KEY"
                    else f"Couldn't connect — retrying\n{err}")
        self._changed()
        if err != "NEEDS_KEY":
            self.retry.start()

    def stop(self) -> None:
        self._gen += 1
        self.retry.stop()
        self.battery_timer.stop()
        was_cloud = self.kind in ("cloud", "lan") and self.wanted
        self.wanted = False
        lp, self.lanp = self.lanp, None
        if lp is not None:
            lp.stop()
            lp.deleteLater()
        la, self.lan_audio = self.lan_audio, None
        if la is not None:
            la.stop()
            la.deleteLater()
        self.player.stop()
        self.player.setSource(QUrl())
        if was_cloud:
            self.ctx.proxies.release(self.serial)
        self.kind = ""

    def _battery_stop(self) -> None:
        log(f"{self.serial}: battery camera stopped after its viewing time (saves its battery)")
        self.stop()
        self.frame = None
        self.msg = "Battery camera paused to save battery\nDouble-click to wake"
        self._changed()

    def _on_error(self, _e, text: str = "") -> None:
        if self.wanted:
            log(f"{self.serial}: PiP player error: {text}")
            self.stop()
            self.msg = "Reconnecting…"
            self._changed()
            self.retry.start()

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self.wanted:
            self._on_error(None, "stream ended")

    def _on_frame(self, frame) -> None:
        if not self.shown and self.frame is not None:
            return    # running in the background: don't make pictures nobody sees
        if self.min_interval:
            import time as _t
            now = _t.monotonic()
            if now - self._last_frame < self.min_interval and self.frame is not None:
                return
            self._last_frame = now
        img = frame.toImage()
        if not img.isNull() and img.width() > self.width_px * 1.2:
            img = img.scaledToWidth(self.width_px, Qt.FastTransformation)
        if not img.isNull():
            self.frame = img
            if self.msg:
                self.msg = ""
            self._changed()


class PipWindow(QWidget):
    closed = Signal()
    open_full = Signal(str)        # serial: open this camera in a normal window
    streams_changed = Signal()     # cameras added/removed (for remembering them)

    def __init__(self, ctx):
        # WindowDoesNotAcceptFocus: clicking or dragging the PiP never takes the keyboard
        # away from what you're doing (a game), so no key press can reach the PiP
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self._why = ""
        self.ctx = ctx
        self.setWindowTitle("HomeCam — picture-in-picture")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self.setMinimumSize(MIN_SIZE)
        self.setCursor(Qt.ArrowCursor)
        self.streams: dict[str, PipStream] = {}
        self.current: str | None = None
        self._muted = True
        self._hover = False
        self._press_pos: QPoint | None = None
        self._big = False
        self._normal_geo: QRect | None = None
        self._closing = False

        self.hide_ui = QTimer(self, singleShot=True, interval=1800, timeout=self._unhover)
        self._gaming = False
        self.game_check = QTimer(self, interval=2000, timeout=self._update_views)
        self.game_check.start()
        # Lock: the PiP stays put and the mouse goes straight through it (to a game),
        # until the unlock key is held
        self._locked = bool(ctx.cfg.get("pip_locked", False))
        self._held = False
        self.lock_poll = QTimer(self, interval=60, timeout=self._poll_unlock_key)
        self.lock_poll.start()
        self.save_geo = QTimer(self, singleShot=True, interval=600, timeout=self._remember)

        geo = ctx.cfg.get("pip_window")
        if not geo:  # older versions remembered one PiP per camera: reuse one of those
            old = ctx.cfg.get("pip", {})
            geo = next(iter(old.values()), None) if isinstance(old, dict) else None
        if geo and self._on_a_screen(QRect(*geo)):
            self.setGeometry(*geo)
        else:
            self._default_place()

    # ---- cameras -------------------------------------------------------------------
    def add_camera(self, cam: Camera) -> None:
        """Show this camera (starting its stream if it isn't running yet)."""
        s = self.streams.get(cam.serial)
        if s is None:
            s = PipStream(self.ctx, cam, self)
            s.changed.connect(self._stream_changed)
            self.streams[cam.serial] = s
            s.start()
            self.streams_changed.emit()
        elif not s.wanted:
            s.start()
        self.show_camera(cam.serial)

    def _update_views(self) -> None:
        """Pictures only for the camera on show, at the PiP's size; fewer per second
        while a full-screen game is in front (when game-friendly mode is on)."""
        gaming = False
        if self.ctx.cfg.get("game_friendly", True):
            from .gamefriendly import fullscreen_app
            gaming = fullscreen_app()
        if gaming != self._gaming:
            self._gaming = gaming
            log(f"PiP: {'full-screen app in front' if gaming else 'no full-screen app in front'}")
        width = max(320, int(self.width() * self.devicePixelRatioF()))
        width -= width % 2
        for k, s in self.streams.items():
            s.set_view(k == self.current, width, 0.0)

    def show_camera(self, serial: str) -> None:
        if serial not in self.streams:
            return
        self.current = serial
        self._update_views()
        for k, s in self.streams.items():  # only the camera on show is heard
            s.set_muted(self._muted or k != serial)
        self.setWindowTitle(f"{self.ctx.display_name(serial)} — PiP")
        self.ctx.cfg.set("pip_current", serial)
        self.update()

    def close_pip(self, why: str) -> None:
        self._why = why
        self.close()

    def remove_camera(self, serial: str, why: str = "") -> None:
        """Stop one camera; close the PiP if it was the last."""
        s = self.streams.pop(serial, None)
        if s is None:
            return
        log(f"{serial}: stopped in the PiP ({why or 'stopped'})")
        s.stop()
        s.deleteLater()
        self.streams_changed.emit()
        if not self.streams:
            self.close_pip(f"last camera stopped ({why or 'stopped'})")
        elif self.current == serial:
            self.show_camera(next(iter(self.streams)))

    def running(self) -> list[str]:
        """Cameras streaming in the PiP (the one on show and those in the background)."""
        return [k for k, s in self.streams.items() if s.wanted]

    def stop_others(self) -> None:
        for k in [k for k in self.streams if k != self.current]:
            self.remove_camera(k, "Stop the other cameras")

    def _stream_changed(self, serial: str) -> None:
        if serial == self.current:
            self.update()

    @property
    def stream(self) -> PipStream | None:
        return self.streams.get(self.current) if self.current else None

    # ---- placement -----------------------------------------------------------
    def _default_place(self) -> None:
        scr = QApplication.primaryScreen().availableGeometry()
        w, h = 420, 236
        self.setGeometry(scr.right() - w - 24, scr.bottom() - h - 24, w, h)

    @staticmethod
    def _on_a_screen(r: QRect) -> bool:
        return any(s.availableGeometry().intersects(r) for s in QApplication.screens())

    def _remember(self) -> None:
        if self.isVisible() and not self._big:
            g = self.geometry()
            self.ctx.cfg.set("pip_window", [g.x(), g.y(), g.width(), g.height()])

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        if getattr(self, "save_geo", None) is not None:  # not while it's being built
            self.save_geo.start()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if getattr(self, "save_geo", None) is not None:
            self.save_geo.start()
        if getattr(self, "game_check", None) is not None and self.streams:
            self._update_views()

    # ---- the hover bar: camera drop-down and labelled buttons ------------------------
    def _bar_font(self, bold=False) -> QFont:
        f = QFont(self.font())
        f.setPointSizeF(9)
        f.setBold(bold)
        return f

    def _buttons(self):
        """[(rect, key, glyph, label)] right to left; labels are dropped if it's too narrow."""
        muted = self._muted
        several = len(self.running()) > 1
        items = [("close", "close", "Close all" if several else "Close")]
        if several:   # stop just the camera on show, keep the rest going
            items.append(("stopone", "stop", "Stop this"))
        items += [("popout", "popout", "Window"),
                  ("mute", "mute" if muted else "volume", "Sound off" if muted else "Sound on"),
                  ("lock", "lock", "Unlock" if self._locked else "Lock")]
        fm = QFontMetrics(self._bar_font())
        widths = [16 + 8 + fm.horizontalAdvance(lbl) + 14 for _k, _g, lbl in items]
        labelled = sum(widths) + 150 <= self.width()
        out, x = [], self.width() - 6
        for (k, g, lbl), w in zip(items, widths):
            w = w if labelled else 30
            out.append((QRect(x - w, 4, w, BAR - 8), k, g, lbl if labelled else ""))
            x -= w + 4
        return out

    def _picker_rect(self) -> QRect:
        btns = self._buttons()
        right = min(r.left() for r, *_ in btns) - 8 if btns else self.width() - 8
        fm = QFontMetrics(self._bar_font(True))
        name = self._picker_text()
        w = min(fm.horizontalAdvance(name) + 40, max(60, right - 8))
        return QRect(6, 4, w, BAR - 8)

    def _picker_text(self) -> str:
        if not self.current:
            return "Choose camera"
        name = self.ctx.display_name(self.current)
        s = self.stream
        if s is not None and s.kind:
            name += " · " + ({"rtsp": "LAN", "lan": "LAN", "ring": "Ring"}.get(s.kind, "Cloud"))
        return name

    # ---- drawing ------------------------------------------------------------------
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = self.rect()
        path = QPainterPath()
        path.addRoundedRect(r.adjusted(0, 0, -1, -1), 10, 10)
        p.setClipPath(path)
        p.fillRect(r, QColor("#000000"))
        s = self.stream
        if s is not None and s.frame is not None:
            img = s.frame.scaled(r.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            p.drawImage((r.width() - img.width()) // 2, (r.height() - img.height()) // 2, img)
        msg = s.msg if s is not None else "No camera"
        if msg:
            p.setPen(QColor(theme.MUTED))
            f = QFont(self.font())
            f.setPointSizeF(9.5)
            p.setFont(f)
            p.drawText(r.adjusted(12, BAR, -12, -12), Qt.AlignCenter | Qt.TextWordWrap, msg)
        if self._hover:
            p.fillRect(QRect(0, 0, r.width(), BAR), QColor(0, 0, 0, 165))
            mouse = self.mapFromGlobal(QCursor.pos())
            # camera drop-down
            pr = self._picker_rect()
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 46 if pr.contains(mouse) else 26))
            p.drawRoundedRect(pr, 7, 7)
            p.setPen(QColor("white"))
            p.setFont(self._bar_font(True))
            text = p.fontMetrics().elidedText(self._picker_text(), Qt.ElideRight, pr.width() - 34)
            p.drawText(pr.adjusted(10, 0, -24, 0), Qt.AlignVCenter | Qt.AlignLeft, text)
            p.setFont(theme.icon_font(9))
            p.drawText(QRect(pr.right() - 22, pr.top(), 18, pr.height()), Qt.AlignCenter, theme.glyph("down"))
            # labelled buttons
            for rect, _k, g, lbl in self._buttons():
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 46 if rect.contains(mouse) else 26))
                p.drawRoundedRect(rect, 7, 7)
                p.setPen(QColor("white"))
                if lbl:
                    p.setFont(theme.icon_font(11))
                    p.drawText(QRect(rect.left() + 8, rect.top(), 16, rect.height()), Qt.AlignCenter, theme.glyph(g))
                    p.setFont(self._bar_font())
                    p.drawText(rect.adjusted(28, 0, -8, 0), Qt.AlignVCenter | Qt.AlignLeft, lbl)
                else:
                    p.setFont(theme.icon_font(12))
                    p.drawText(rect, Qt.AlignCenter, theme.glyph(g))
            # resize grip hint
            p.setPen(QPen(QColor(255, 255, 255, 140), 2))
            br = r.bottomRight()
            for d in (6, 11):
                p.drawLine(br.x() - d, br.y() - 3, br.x() - 3, br.y() - d)
        if self._locked:
            badge = QRect(r.width() - 28, r.height() - 26, 22, 20) if not self._hover else \
                QRect(8, r.height() - 28, r.width() - 16, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(badge, 6, 6)
            p.setPen(QColor(255, 255, 255, 200))
            if self._hover:   # unlock key held
                p.setFont(self._bar_font())
                p.drawText(badge, Qt.AlignCenter,
                           f"Unlocked while you hold {self.unlock_key_label()} — click Unlock to keep it unlocked")
            else:
                p.setFont(theme.icon_font(10))
                p.drawText(badge, Qt.AlignCenter, theme.glyph("lock"))
        p.setClipping(False)
        p.setPen(QPen(QColor(theme.ACCENT if self._hover else "#2a2f39"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(0, 0, -1, -1), 10, 10)
        p.end()

    # ---- mouse: drag to move, edges/corners to resize -----------------------------------
    def _edges_at(self, pos: QPoint):
        r = self.rect()
        edges = Qt.Edge(0)
        if pos.x() <= EDGE:
            edges |= Qt.LeftEdge
        if pos.x() >= r.width() - EDGE:
            edges |= Qt.RightEdge
        if pos.y() <= EDGE:
            edges |= Qt.TopEdge
        if pos.y() >= r.height() - EDGE:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def _cursor_for(edges):
        L, R, T, B = Qt.LeftEdge, Qt.RightEdge, Qt.TopEdge, Qt.BottomEdge
        if edges in (T | L, B | R):
            return Qt.SizeFDiagCursor
        if edges in (T | R, B | L):
            return Qt.SizeBDiagCursor
        if edges in (L, R):
            return Qt.SizeHorCursor
        if edges in (T, B):
            return Qt.SizeVerCursor
        return Qt.SizeAllCursor

    def _control_at(self, pos: QPoint) -> str | None:
        if not self._hover:
            return None
        if self._picker_rect().contains(pos):
            return "picker"
        for rect, k, *_ in self._buttons():
            if rect.contains(pos):
                return k
        return None

    def enterEvent(self, e) -> None:
        if not self._interactive():
            return super().enterEvent(e)
        self._hover = True
        self.hide_ui.stop()
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self.hide_ui.start()
        super().leaveEvent(e)

    def _unhover(self) -> None:
        if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._hover = False
            self.update()

    def mouseMoveEvent(self, e) -> None:
        if not self._interactive():
            return e.ignore()
        pos = e.position().toPoint()
        if not self._hover:
            self._hover = True
        edges = self._edges_at(pos)
        if self._control_at(pos):
            self.setCursor(Qt.PointingHandCursor)
        elif edges:
            self.setCursor(self._cursor_for(edges))
        else:
            self.setCursor(Qt.SizeAllCursor)
        self.update()
        super().mouseMoveEvent(e)

    def mousePressEvent(self, e) -> None:
        if not self._interactive():
            return e.ignore()
        if e.button() != Qt.LeftButton:
            return super().mousePressEvent(e)
        pos = e.position().toPoint()
        ctl = self._control_at(pos)
        if ctl:
            self._click(ctl)
            return
        edges = self._edges_at(pos)
        handle = self.windowHandle()
        # native move/resize: works across monitors, with Windows' own snapping
        if handle is not None:
            if edges and handle.startSystemResize(edges):
                return
            if not edges and handle.startSystemMove():
                return
        self._press_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseReleaseEvent(self, e) -> None:
        self._press_pos = None
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:
        if not self._interactive() or self._control_at(e.position().toPoint()):
            return
        s = self.stream
        if s is not None and not s.wanted:
            s.start()
            return
        if not self._big:
            self._normal_geo = self.geometry()
            scr = self.screen().availableGeometry()
            w = min(scr.width() // 2, self.width() * 2)
            h = int(w * 9 / 16)
            x = min(max(scr.left(), self.x()), scr.right() - w)
            y = min(max(scr.top(), self.y()), scr.bottom() - h)
            self.setGeometry(x, y, w, h)
            self._big = True
        else:
            if self._normal_geo:
                self.setGeometry(self._normal_geo)
            self._big = False

    def _click(self, key: str) -> None:
        if key == "close":
            self.close_pip("Close button")
        elif key == "stopone" and self.current:
            self.remove_camera(self.current, "Stop this button")
        elif key == "popout" and self.current:
            self.open_full.emit(self.current)  # the app moves it out of the PiP
        elif key == "mute":
            self.toggle_mute()
        elif key == "lock":
            self.set_locked(not self._locked)
        elif key == "picker":
            self._camera_menu().exec(self.mapToGlobal(self._picker_rect().bottomLeft() + QPoint(0, 4)))

    # ---- lock (click-through) ----------------------------------------------------------
    def unlock_key_label(self) -> str:
        from .gamefriendly import UNLOCK_KEYS
        return UNLOCK_KEYS.get(self.ctx.cfg.get("pip_unlock_key", "caps"), UNLOCK_KEYS["caps"])[0]

    def set_locked(self, locked: bool) -> None:
        self._locked = locked
        self.ctx.cfg.set("pip_locked", locked)
        log(f"PiP {'locked: clicks go through it (hold ' + self.unlock_key_label() + ' to use it)' if locked else 'unlocked'}")
        if locked:
            self._hover = self._held
        self._apply_lock()
        self.update()

    def _interactive(self) -> bool:
        return not self._locked or self._held

    def _apply_lock(self) -> None:
        through = not self._interactive()
        from .gamefriendly import set_click_through
        if not set_click_through(int(self.winId()) if self.isVisible() else 0, through):
            # not Windows (or it failed): Qt's own way (re-shows the window)
            if bool(self.windowFlags() & Qt.WindowTransparentForInput) != through and self.isVisible():
                self.setWindowFlag(Qt.WindowTransparentForInput, through)
                self.show()

    def _poll_unlock_key(self) -> None:
        if not self._locked:
            if self._held:
                self._held = False
            return
        from .gamefriendly import key_held
        held = key_held(self.ctx.cfg.get("pip_unlock_key", "caps"))
        if held == self._held:
            return
        self._held = held
        self._apply_lock()
        inside = self.frameGeometry().contains(QCursor.pos())
        self._hover = held and inside
        if not held:
            self._press_pos = None
        self.update()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if self._locked:
            QTimer.singleShot(0, self._apply_lock)

    def toggle_mute(self) -> None:
        self._muted = not self._muted
        if self.current:
            self.show_camera(self.current)
        self.update()

    def _camera_menu(self) -> QMenu:
        m = QMenu(self)
        m.setToolTipsVisible(True)
        cams = sorted(self.ctx.backend.cameras.values(), key=lambda c: self.ctx.display_name(c.serial).lower())
        for cam in cams:
            running = cam.serial in self.streams and self.streams[cam.serial].wanted
            label = self.ctx.display_name(cam.serial)
            if not cam.online:
                label += "  (offline)"
            elif running and cam.serial != self.current:
                label += "  · running"
            act = m.addAction(label, lambda c=cam: self.add_camera(c))
            act.setCheckable(True)
            act.setChecked(cam.serial == self.current)
            act.setEnabled(cam.online or cam.serial in self.streams)
        if len(self.streams) > 1:
            m.addSeparator()
            hdr = m.addAction("Stop a camera (the others keep running)")
            hdr.setEnabled(False)
            for k in sorted(self.streams, key=lambda k: self.ctx.display_name(k).lower()):
                m.addAction(f"■  Stop {self.ctx.display_name(k)}", lambda k=k: self.remove_camera(k, "camera drop-down"))
        return m

    def contextMenuEvent(self, e) -> None:
        if not self._interactive():
            return e.ignore()
        m = QMenu(self)
        m.addMenu(self._camera_menu()).setText("Switch camera")
        if self.current:
            m.addAction("Open in a normal window", lambda: self.open_full.emit(self.current))
        m.addAction("Sound on" if self._muted else "Sound off", self.toggle_mute)
        sz = m.addMenu("Size")
        for label, w in (("Small", 320), ("Medium", 480), ("Large", 720)):
            sz.addAction(label, lambda w=w: self.resize(w, int(w * 9 / 16)))
        q = m.addMenu("Quality")
        for label, key in (("Lighter (sub stream)", "sub"), ("Full quality (main stream)", "main")):
            act = q.addAction(label, lambda k=key: self._set_quality(k))
            act.setCheckable(True)
            act.setChecked(self.ctx.cfg.get("pip_stream", "sub") == key)
        m.addSeparator()
        if self.stream is not None:
            m.addAction("Reconnect", lambda s=self.stream: (s.stop(), s.start()))
        if len(self.streams) > 1 and self.current:
            m.addAction(f"Stop {self.ctx.display_name(self.current)}",
                        lambda s=self.current: self.remove_camera(s, "right-click menu"))
            m.addAction("Stop the other cameras", self.stop_others)
        m.addSeparator()
        m.addAction("Unlock" if self._locked else f"Lock in place (mouse goes through; hold {self.unlock_key_label()} to use it)",
                    lambda: self.set_locked(not self._locked))
        keys = m.addMenu("Key to hold to unlock")
        from .gamefriendly import UNLOCK_KEYS
        for k, (label, _vk) in UNLOCK_KEYS.items():
            a = keys.addAction(label, lambda k=k: self.ctx.cfg.set("pip_unlock_key", k))
            a.setCheckable(True)
            a.setChecked(self.ctx.cfg.get("pip_unlock_key", "caps") == k)
        m.addSeparator()
        m.addAction("Close (stops all cameras)", lambda: self.close_pip("right-click menu"))
        m.exec(e.globalPos())

    def _set_quality(self, key: str) -> None:
        self.ctx.cfg.set("pip_stream", key)
        for s in self.streams.values():
            if s.wanted:
                s.stop()
                s.start()

    def closeEvent(self, e) -> None:
        log(f"PiP closed ({self._why or 'closed by HomeCam or Windows'}; cameras: "
            f"{', '.join(self.streams) or 'none'})")
        self._why = ""
        self._remember()
        self._closing = True
        for s in list(self.streams.values()):
            s.stop()
        self.closed.emit()
        super().closeEvent(e)
