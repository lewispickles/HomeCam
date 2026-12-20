"""Notifications you control: per-camera rules, quiet hours, snooze, cooldowns,
and a choice of HomeCam's own snapshot pop-up and/or a Windows notification."""
from __future__ import annotations

import datetime as dt
import sys
import time

from PySide6.QtCore import QPoint, QTimer, Qt, Signal
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QPushButton,
                               QSystemTrayIcon, QVBoxLayout)

from . import theme
from .backend import Event
from .config import EVENT_LABELS
from .events import ImageCache, pixmap_from
from .live import Context


def _in_quiet(now: dt.time, start: str, end: str) -> bool:
    try:
        s = dt.time.fromisoformat(start)
        e = dt.time.fromisoformat(end)
    except ValueError:
        return False
    return s <= now < e if s <= e else (now >= s or now < e)


def _beep(doorbell: bool = False) -> None:
    if sys.platform.startswith("win"):
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION if doorbell else winsound.MB_ICONASTERISK)
            return
        except Exception:
            pass
    QApplication.beep()


class Popup(QFrame):
    """A small always-on-top card with the snapshot. Click it to open the event."""
    clicked = Signal(object)
    live = Signal(str)
    closed = Signal(object)

    def __init__(self, ctx: Context, ev: Event, seconds: int):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.ev = ev
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_DeleteOnClose)
        colour = theme.CATEGORY_COLOURS.get(ev.category, theme.ACCENT)
        self.setObjectName("popup")
        self.setStyleSheet(f"QFrame#popup {{ background: {theme.PANEL}; border: 1px solid {theme.BORDER}; "
                           f"border-left: 4px solid {colour}; border-radius: 12px; }}"
                           f"QLabel {{ border: none; background: transparent; }}")
        self.setFixedWidth(360)
        self.img = QLabel("…")
        self.img.setFixedSize(328, 184)
        self.img.setAlignment(Qt.AlignCenter)
        self.img.setStyleSheet(f"background: #0b0d10; border-radius: 8px; color: {theme.MUTED};")
        head = QLabel(f"<b>{ctx.display_name(ev.serial)}</b> &nbsp;"
                      f"<span style='color:{colour}'>{EVENT_LABELS.get(ev.category, ev.category)}</span>"
                      f"&nbsp; <span style='color:{theme.MUTED}'>{ev.when:%H:%M:%S}</span>")
        x = theme.icon_button("close", "Dismiss", size=26, px=11)
        x.clicked.connect(self.close)
        top = QHBoxLayout()
        top.addWidget(head, 1)
        top.addWidget(x)
        b_live = QPushButton("  View live")
        theme.set_icon(b_live, "live", px=13)
        b_live.clicked.connect(lambda: (self.live.emit(ev.serial), self.close()))
        b_open = QPushButton("  Open event")
        b_open.setObjectName("primary")
        theme.set_icon(b_open, "events", "white", 13)
        b_open.clicked.connect(lambda: (self.clicked.emit(ev), self.close()))
        btns = QHBoxLayout()
        btns.addWidget(b_live)
        btns.addWidget(b_open)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 12, 12)
        lay.setSpacing(8)
        lay.addLayout(top)
        lay.addWidget(self.img)
        lay.addLayout(btns)
        self.seconds = max(3, seconds)
        self.timer = QTimer(self, singleShot=True, timeout=self.close)
        self.timer.start(self.seconds * 1000)

    def set_image(self, data) -> None:
        pm = pixmap_from(data)
        if pm:
            from .events import rounded
            self.img.setPixmap(rounded(pm, self.img.size(), 8))
            if self.ev.serial.startswith("ring-") and self.timer.isActive():
                # the doorbell picture comes a few seconds after the alert: give it
                # the full time on screen once it's in (and again if a better one follows)
                self.timer.start(self.seconds * 1000)
        elif self.ev.serial.startswith("ring-"):
            self.img.setText("Getting the picture…")
            self.timer.start(max(self.seconds, 45) * 1000)  # stay up until it's in
        else:
            self.img.setText("no picture")

    def enterEvent(self, e) -> None:  # hovering keeps it open
        self.timer.stop()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self.timer.start(4000)
        super().leaveEvent(e)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.ev)
            self.close()

    def closeEvent(self, e) -> None:
        self.closed.emit(self)
        super().closeEvent(e)


class Notifier:
    def __init__(self, ctx: Context, images: ImageCache, tray: QSystemTrayIcon,
                 open_event, open_live):
        self.ctx, self.images, self.tray = ctx, images, tray
        self.open_event, self.open_live = open_event, open_live
        self.popups: list[Popup] = []
        self.last_sent: dict[str, float] = {}
        self._tray_event: Event | None = None
        tray.messageClicked.connect(self._tray_clicked)

    # ---- rules -------------------------------------------------------------
    def should_notify(self, ev: Event) -> bool:
        n = self.ctx.cfg.get("notify")
        if not n.get("enabled", True):
            return False
        if time.time() < float(n.get("snooze_until", 0)):
            return False
        if self.ctx.cfg.cam(ev.serial).get("hidden"):
            return False
        rule = self.ctx.cfg.rule(ev.serial)
        if not rule.get("enabled", True) or ev.category not in rule.get("types", []):
            return False
        if n.get("quiet_enabled") and _in_quiet(dt.datetime.now().time(), n.get("quiet_start", "23:00"),
                                                n.get("quiet_end", "07:00")):
            if not (ev.category == "doorbell" and n.get("quiet_allow_doorbell", True)):
                return False
        key = f"{ev.serial}:{ev.category}"
        cooldown = int(rule.get("cooldown_s", 60))
        if time.time() - self.last_sent.get(key, 0) < cooldown:
            return False
        self.last_sent[key] = time.time()
        return True

    def handle(self, events: list[Event]) -> None:
        # oldest first, and only reasonably fresh ones (skip a backlog after sleep)
        cutoff = (time.time() - 15 * 60) * 1000
        for ev in sorted(events, key=lambda e: e.time_ms):
            if ev.time_ms >= cutoff and self.should_notify(ev):
                self.show(ev)

    # ---- output -----------------------------------------------------------
    def show(self, ev: Event, test: bool = False) -> None:
        n = self.ctx.cfg.get("notify")
        style = n.get("style", "popup")
        if n.get("sound", True):
            _beep(ev.category == "doorbell")
        if style in ("windows", "both"):
            self._tray_event = ev
            self.tray.showMessage(f"{self.ctx.display_name(ev.serial)} — {EVENT_LABELS.get(ev.category)}",
                                  f"{ev.when:%H:%M:%S}" + (" (test)" if test else ""),
                                  theme.app_icon(alert=True), 8000)
        if style in ("popup", "both"):
            p = Popup(self.ctx, ev, int(n.get("popup_seconds", 8)))
            p.clicked.connect(self.open_event)
            p.live.connect(self.open_live)
            p.closed.connect(self._closed)
            self.popups.append(p)
            while len(self.popups) > 4:
                self.popups[0].close()
            self._place()
            p.show()
            if test and not ev.pic:
                p.set_image(None)
            else:
                self.images.get(ev, p.set_image)

    def _closed(self, p) -> None:
        if p in self.popups:
            self.popups.remove(p)
            self._place()

    def _place(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        corner = self.ctx.cfg.get("notify").get("popup_corner", "bottom-right")
        y_off = 12
        for p in reversed(self.popups):
            p.adjustSize()
            h, w = p.sizeHint().height(), p.width()
            x = screen.right() - w - 12 if "right" in corner else screen.left() + 12
            if corner.startswith("bottom"):
                y = screen.bottom() - h - y_off
            else:
                y = screen.top() + y_off
            p.move(QPoint(x, y))
            y_off += h + 8

    def _tray_clicked(self) -> None:
        if self._tray_event:
            self.open_event(self._tray_event)

    def test(self) -> None:
        serial = next(iter(self.ctx.backend.cameras), "TEST")
        ev = Event(msg_id=f"test-{time.time()}", serial=serial, channel=1,
                   time_ms=int(time.time() * 1000), category="person",
                   title="Test notification", detail="", pic="")
        self.show(ev, test=True)
