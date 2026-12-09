"""Picture-in-picture: a small, borderless, always-on-top camera window.

- Hold left-click anywhere on it and drag to move it (to any monitor).
- Drag a corner or edge to resize it.
- Hover to see the camera name and buttons; double-click to toggle a bigger size.
- Right-click for more options. Position and size are remembered per camera.

The video is drawn by this widget itself (via a QVideoSink) rather than a
QVideoWidget, so mouse dragging always reaches the window.
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from . import theme
from .backend import Camera
from .config import log
from .workers import run_async

EDGE = 10          # px from the border that counts as a resize handle
MIN_SIZE = QSize(200, 120)


class PipWindow(QWidget):
    closed = Signal(str)
    open_full = Signal(str)

    def __init__(self, ctx, cam: Camera):
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.ctx, self.cam, self.serial = ctx, cam, cam.serial
        self.setWindowTitle(f"{ctx.display_name(cam.serial)} — PiP")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self.setMinimumSize(MIN_SIZE)
        self.setCursor(Qt.ArrowCursor)
        self._frame: QImage | None = None
        self._hover = False
        self._msg = "Connecting…"
        self._kind = ""
        self._gen = 0
        self._wanted = False
        self._press_pos: QPoint | None = None
        self._big = False
        self._normal_geo: QRect | None = None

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
        self.hide_ui = QTimer(self, singleShot=True, interval=1800, timeout=self._unhover)
        self.save_geo = QTimer(self, singleShot=True, interval=600, timeout=self._remember)
        self.battery_timer = QTimer(self, singleShot=True, timeout=self._battery_stop)

        geo = ctx.cfg.get("pip", {}).get(cam.serial)
        if geo and self._on_a_screen(QRect(*geo)):
            self.setGeometry(*geo)
        else:
            self._default_place()

    # ---- placement -----------------------------------------------------------
    def _default_place(self) -> None:
        scr = QApplication.primaryScreen().availableGeometry()
        w, h = 400, 225
        n = len(self.ctx.cfg.get("pip", {}))
        self.setGeometry(scr.right() - w - 24, scr.bottom() - h - 24 - n * 30, w, h)

    @staticmethod
    def _on_a_screen(r: QRect) -> bool:
        return any(s.availableGeometry().intersects(r) for s in QApplication.screens())

    def _remember(self) -> None:
        if self.isVisible() and not self._big:
            g = self.geometry()
            pips = self.ctx.cfg.data.setdefault("pip", {})
            pips[self.serial] = [g.x(), g.y(), g.width(), g.height()]
            self.ctx.cfg.save()

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        self.save_geo.start()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.save_geo.start()

    # ---- streaming ---------------------------------------------------------------
    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self._wanted:
            self.start()

    def start(self) -> None:
        self._wanted = True
        self._gen += 1
        gen = self._gen
        self._msg = "Connecting…"
        self.update()
        cam = self.ctx.backend.cameras.get(self.serial, self.cam)
        stream = self.ctx.cfg.get("pip_stream", "sub")
        run_async(lambda: self.ctx.resolve_url(cam, stream),
                  lambda res: self._got(gen, res), lambda err: self._failed(gen, err))

    def _got(self, gen: int, res) -> None:
        kind, url = res
        if gen != self._gen or not self._wanted:
            if kind == "cloud":
                self.ctx.proxies.release(self.serial)
            return
        self._kind = kind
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

    def _failed(self, gen: int, err: str) -> None:
        if gen != self._gen:
            return
        self._wanted = False
        self._msg = ("Unlock this camera in the main window first" if err == "NEEDS_KEY"
                     else f"Couldn't connect — retrying\n{err}")
        self.update()
        if err != "NEEDS_KEY":
            self._wanted = False
            self.retry.start()

    def stop(self) -> None:
        self._gen += 1
        self.retry.stop()
        self.battery_timer.stop()
        was_cloud = self._kind == "cloud" and self._wanted
        self._wanted = False
        self.player.stop()
        self.player.setSource(QUrl())
        if was_cloud:
            self.ctx.proxies.release(self.serial)
        self._kind = ""

    def _battery_stop(self) -> None:
        self.stop()
        self._frame = None
        self._msg = "Battery camera paused to save battery\nDouble-click to wake"
        self.update()

    def _on_error(self, _e, text: str = "") -> None:
        if self._wanted:
            log(f"{self.serial}: PiP player error: {text}")
            self.stop()
            self._msg = "Reconnecting…"
            self.update()
            self.retry.start()

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self._wanted:
            self._on_error(None, "stream ended")

    def _on_frame(self, frame) -> None:
        img = frame.toImage()
        if not img.isNull():
            self._frame = img
            self._msg = ""
            self.update()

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
        if self._frame is not None:
            img = self._frame.scaled(r.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            p.drawImage((r.width() - img.width()) // 2, (r.height() - img.height()) // 2, img)
        if self._msg:
            p.setPen(QColor(theme.MUTED))
            f = QFont(self.font())
            f.setPointSizeF(9.5)
            p.setFont(f)
            p.drawText(r.adjusted(12, 12, -12, -12), Qt.AlignCenter | Qt.TextWordWrap, self._msg)
        if self._hover:
            # top bar with the name and buttons
            p.fillRect(QRect(0, 0, r.width(), 34), QColor(0, 0, 0, 150))
            p.setPen(QColor("white"))
            f = QFont(self.font())
            f.setPointSizeF(9.5)
            f.setBold(True)
            p.setFont(f)
            name = self.ctx.display_name(self.serial)
            if self._kind:
                name += "  ·  " + ("LAN" if self._kind == "rtsp" else "Cloud")
            p.drawText(QRect(12, 0, r.width() - 110, 34), Qt.AlignVCenter | Qt.AlignLeft,
                       p.fontMetrics().elidedText(name, Qt.ElideRight, r.width() - 120))
            ic = theme.icon_font(13)
            p.setFont(ic)
            for rect, g in self._buttons():
                p.drawText(rect, Qt.AlignCenter, theme.glyph(g))
            # resize grip hint
            p.setPen(QPen(QColor(255, 255, 255, 140), 2))
            br = r.bottomRight()
            for d in (6, 11):
                p.drawLine(br.x() - d, br.y() - 3, br.x() - 3, br.y() - d)
        p.setClipping(False)
        p.setPen(QPen(QColor(theme.ACCENT if self._hover else "#2a2f39"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(0, 0, -1, -1), 10, 10)
        p.end()

    def _buttons(self):
        w = self.width()
        mute = "mute" if self.audio.isMuted() else "volume"
        return [(QRect(w - 34, 2, 30, 30), "close"), (QRect(w - 66, 2, 30, 30), "popout"),
                (QRect(w - 98, 2, 30, 30), mute)]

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

    def enterEvent(self, e) -> None:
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
        pos = e.position().toPoint()
        if not self._hover:
            self._hover = True
            self.update()
        over_button = any(rect.contains(pos) for rect, _ in self._buttons()) if self._hover else False
        edges = self._edges_at(pos)
        if over_button:
            self.setCursor(Qt.PointingHandCursor)
        elif edges:
            self.setCursor(self._cursor_for(edges))
        else:
            self.setCursor(Qt.SizeAllCursor)
        super().mouseMoveEvent(e)

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.LeftButton:
            return super().mousePressEvent(e)
        pos = e.position().toPoint()
        for rect, g in self._buttons():
            if self._hover and rect.contains(pos):
                self._click_button(g)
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
        if not self._wanted:
            self.start()
            return
        # toggle between its normal size and a larger one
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

    def _click_button(self, g: str) -> None:
        if g == "close":
            self.close()
        elif g == "popout":
            self.open_full.emit(self.serial)
            self.close()
        elif g in ("mute", "volume"):
            self.audio.setMuted(not self.audio.isMuted())
            self.update()

    def contextMenuEvent(self, e) -> None:
        m = QMenu(self)
        m.addAction("Open in a normal window", lambda: (self.open_full.emit(self.serial), self.close()))
        m.addAction("Sound on" if self.audio.isMuted() else "Sound off",
                    lambda: (self.audio.setMuted(not self.audio.isMuted()), self.update()))
        sz = m.addMenu("Size")
        for label, w in (("Small", 320), ("Medium", 480), ("Large", 720)):
            sz.addAction(label, lambda w=w: self.resize(w, int(w * 9 / 16)))
        q = m.addMenu("Quality")
        for label, key in (("Lighter (sub stream)", "sub"), ("Full quality (main stream)", "main")):
            act = q.addAction(label, lambda k=key: self._set_quality(k))
            act.setCheckable(True)
            act.setChecked(self.ctx.cfg.get("pip_stream", "sub") == key)
        m.addSeparator()
        m.addAction("Reconnect", lambda: (self.stop(), self.start()))
        m.addAction("Close", self.close)
        m.exec(e.globalPos())

    def _set_quality(self, key: str) -> None:
        self.ctx.cfg.set("pip_stream", key)
        self.stop()
        self.start()

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e) -> None:
        self._remember()
        self.stop()
        self.closed.emit(self.serial)
        super().closeEvent(e)
