"""Events timeline: detections with snapshots, filters by day/camera/type."""
from __future__ import annotations

import datetime as dt
import hashlib

from PySide6.QtCore import QDate, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QPushButton, QSplitter,
                               QVBoxLayout, QWidget)

from . import theme
from .backend import Event
from .config import EVENT_LABELS, EVENT_TYPES, cache_dir
from .live import Context
from .workers import run_async

THUMB = QSize(136, 78)


class ImageCache:
    """Snapshot bytes cached on disk (alarm picture URLs expire, the images don't)."""
    def __init__(self, ctx: Context):
        self.ctx = ctx
        from collections import OrderedDict
        self.mem: "OrderedDict[str, bytes]" = OrderedDict()   # small in-memory cache; disk holds the rest
        self.mem_max = 80
        self.pending: dict[str, list] = {}
        self._prune()

    def _remember(self, key: str, data: bytes) -> None:
        self.mem[key] = data
        self.mem.move_to_end(key)
        while len(self.mem) > self.mem_max:
            self.mem.popitem(last=False)

    def _path(self, ev: Event):
        h = hashlib.sha1(ev.key.encode()).hexdigest()[:20]
        return cache_dir() / f"{h}.jpg"

    def _prune(self, keep: int = 1500) -> None:
        try:
            files = sorted(cache_dir().glob("*.jpg"), key=lambda p: p.stat().st_mtime)
            for p in files[:-keep]:
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def ring_ready(self, key: str, data: bytes | None = None) -> None:
        """A Ring snapshot arrived: keep it and update anything waiting for it."""
        ring = getattr(self.ctx, "ring", None)
        data = data or (ring.image(key) if ring is not None else None)
        if not data:
            return
        self._remember(key, data)
        h = hashlib.sha1(key.encode()).hexdigest()[:20]
        try:
            (cache_dir() / f"{h}.jpg").write_bytes(data)
        except Exception:
            pass
        # Ring: keep listening, a better picture (from live video) can follow the first
        cbs = self.pending.get(key, []) if key.startswith("ring-") else self.pending.pop(key, [])
        for cb in list(cbs):
            try:
                cb(data)
            except RuntimeError:
                pass  # that popup or row has gone

    def get(self, ev: Event, callback) -> None:
        """callback(bytes | None) on the GUI thread."""
        import time as _t
        if ev.serial.startswith("ring-") and _t.time() * 1000 - ev.time_ms < 600_000:
            # a recent doorbell event: its picture can still be upgraded (snapshot ->
            # live video frame), so keep this caller updated
            lst = self.pending.setdefault(ev.key, [])
            if callback not in lst:
                lst.append(callback)
        if ev.key in self.mem:
            self.mem.move_to_end(ev.key)
            callback(self.mem[ev.key])
            return
        p = self._path(ev)
        if ev.serial.startswith("ring-") and not p.exists():
            # Ring: the snapshot is taken when the bell is pressed and arrives a few
            # seconds later; show a placeholder now and the picture when it's in
            ring = getattr(self.ctx, "ring", None)
            data = ring.image(ev.key) if ring is not None else None
            if data:
                self.ring_ready(ev.key, data)
                callback(data)
                return
            if ring is not None:
                ring.request_picture(ev.key)   # take one from its recording
            callback(None)
            return
        if p.exists():
            data = p.read_bytes()
            self._remember(ev.key, data)
            callback(data)
            return
        if not ev.pic:
            callback(None)
            return
        if ev.key in self.pending:
            self.pending[ev.key].append(callback)
            return
        self.pending[ev.key] = [callback]
        code = self.ctx.cfg.code(ev.serial)

        def work():
            return self.ctx.backend.fetch_image(ev.pic, code, ev.serial)

        def done(data):
            if data:
                self._remember(ev.key, data)
                try:
                    p.write_bytes(data)
                except Exception:
                    pass
            for cb in self.pending.pop(ev.key, []):
                cb(data)

        run_async(work, done, lambda _e: done(None))


def pixmap_from(data: bytes | None) -> QPixmap | None:
    if not data:
        return None
    pm = QPixmap()
    return pm if pm.loadFromData(data) else None


def rounded(pm: QPixmap, size: QSize, radius: int = 8) -> QPixmap:
    """Crop-to-fill and round the corners of a picture."""
    scaled = pm.scaled(size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = (scaled.width() - size.width()) // 2
    y = (scaled.height() - size.height()) // 2
    scaled = scaled.copy(x, y, size.width(), size.height())
    out = QPixmap(size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, size.width(), size.height(), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, scaled)
    p.end()
    return out


def relative(when: dt.datetime) -> str:
    secs = (dt.datetime.now() - when).total_seconds()
    if secs < 0 or when.date() != dt.date.today():
        return when.strftime("%a %d %b, %H:%M")
    if secs < 60:
        return "Just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    return f"{int(secs // 3600)} h ago · {when:%H:%M}"


class EventRow(QWidget):
    def __init__(self, ctx: Context, ev: Event):
        super().__init__()
        self.ev = ev
        self.thumb = QLabel()
        self.thumb.setFixedSize(THUMB)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setStyleSheet(f"background: {theme.PANEL2}; border-radius: 8px; color: {theme.MUTED};")
        self.thumb.setFont(theme.icon_font(18))
        self.thumb.setText(theme.glyph("picture"))
        colour = theme.CATEGORY_COLOURS.get(ev.category, theme.MUTED)
        badge = QLabel(theme.glyph(ev.category if ev.category != "vehicle" else "car"))
        badge.setFont(theme.icon_font(12))
        badge.setFixedSize(24, 24)
        badge.setAlignment(Qt.AlignCenter)
        badge.setStyleSheet(f"background: {colour}; color: white; border-radius: 12px;")
        kind = QLabel(EVENT_LABELS.get(ev.category, ev.category))
        kind.setStyleSheet(f"color: {colour}; font-weight: 600;")
        name = QLabel(ctx.display_name(ev.serial))
        name.setStyleSheet("font-weight: 600; font-size: 10.5pt;")
        when = QLabel(f"{relative(ev.when)}")
        when.setObjectName("sub")
        when.setToolTip(ev.when.strftime("%A %d %B %Y, %H:%M:%S"))
        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(badge)
        top.addWidget(kind)
        top.addStretch(1)
        text = QVBoxLayout()
        text.setSpacing(3)
        text.addStretch(1)
        text.addLayout(top)
        text.addWidget(name)
        text.addWidget(when)
        text.addStretch(1)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 8, 10, 8)
        lay.setSpacing(12)
        lay.addWidget(self.thumb)
        lay.addLayout(text, 1)
        self.loaded = False

    def set_image(self, data) -> None:
        pm = pixmap_from(data)
        if pm:
            self.thumb.setPixmap(rounded(pm, THUMB))
        else:
            self.thumb.setText(theme.glyph("lock") if self.ev.pic else theme.glyph("picture"))
            self.thumb.setToolTip("Picture is encrypted — unlock the camera" if self.ev.pic else "No picture")


class EventsView(QWidget):
    open_live = Signal(str)
    find_clip = Signal(str, object, object)   # serial, datetime, event

    def __init__(self, ctx: Context, images: ImageCache):
        super().__init__()
        self.ctx, self.images = ctx, images
        self.setObjectName("page")
        self.events: list[Event] = []
        self.today_events: list[Event] = []
        self.type_filter = set(EVENT_TYPES)

        title = QLabel("Events")
        title.setObjectName("h1")
        self.count = QLabel()
        self.count.setObjectName("sub")
        tcol = QVBoxLayout()
        tcol.setSpacing(0)
        tcol.addWidget(title)
        tcol.addWidget(self.count)
        self.btn_prev = theme.icon_button("chevron_left", "Previous day", size=34, px=13, obj="ghost")
        self.btn_next = theme.icon_button("chevron_right", "Next day", size=34, px=13, obj="ghost")
        self.btn_prev.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(-1)))
        self.btn_next.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(1)))
        self.date = theme.DatePicker(QDate.currentDate())
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("ddd d MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        self.date.dateChanged.connect(self.reload)
        self.btn_today = QPushButton("Today")
        self.btn_today.clicked.connect(lambda: self.date.setDate(QDate.currentDate()))
        self.cam_box = QComboBox()
        self.cam_box.setMinimumWidth(170)
        self.cam_box.currentIndexChanged.connect(self._refilter)
        self.btn_refresh = theme.text_button("refresh", "Refresh", "Check for new events now", height=34)
        self.btn_refresh.clicked.connect(self.reload)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        bar.addLayout(tcol)
        bar.addStretch(1)
        bar.addWidget(self.cam_box)
        bar.addSpacing(8)
        bar.addWidget(self.btn_prev)
        bar.addWidget(self.date)
        bar.addWidget(self.btn_next)
        bar.addWidget(self.btn_today)
        bar.addWidget(self.btn_refresh)

        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.chip_btns = {}
        for t in EVENT_TYPES:
            b = QPushButton(EVENT_LABELS[t])
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setChecked(True)
            b.setCursor(Qt.PointingHandCursor)
            col = theme.CATEGORY_COLOURS.get(t, theme.MUTED)
            r, g, bl = int(col[1:3], 16), int(col[3:5], 16), int(col[5:7], 16)
            b.setStyleSheet(f"QPushButton#chip:checked {{ background: rgba({r},{g},{bl},0.22); "
                            f"border-color: {col}; color: white; }}")
            b.toggled.connect(self._chips_changed)
            self.chip_btns[t] = b
            chips.addWidget(b)
        chips.addStretch(1)

        self.list = QListWidget()
        self.list.setSpacing(1)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.currentItemChanged.connect(self._select)
        self.list.verticalScrollBar().valueChanged.connect(lambda _v: self._lazy.start())
        self._lazy = QTimer(self, singleShot=True, interval=120, timeout=self._load_visible)
        self.empty = QLabel("No events for this day")
        self.empty.setObjectName("sub")
        self.empty.setAlignment(Qt.AlignCenter)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.list, 1)
        ll.addWidget(self.empty, 1)
        self.empty.hide()

        # detail pane (a card)
        self.big = QLabel()
        self.big.setAlignment(Qt.AlignCenter)
        self.big.setMinimumSize(380, 230)
        self.big.setStyleSheet(f"background: #0b0d10; border-radius: 10px; color: {theme.MUTED};")
        self.big.setText("Select an event to see its snapshot")
        self.info_title = QLabel()
        self.info_title.setObjectName("h2")
        self.info = QLabel()
        self.info.setObjectName("sub")
        self.info.setWordWrap(True)
        self.btn_live = QPushButton("  View live")
        theme.set_icon(self.btn_live, "live", px=14)
        self.btn_clip = QPushButton("  Watch CloudPlay clip")
        self.btn_clip.setObjectName("primary")
        theme.set_icon(self.btn_clip, "play", "white", 13)
        self.btn_save = QPushButton("  Save picture")
        theme.set_icon(self.btn_save, "save", px=14)
        for b in (self.btn_live, self.btn_clip, self.btn_save):
            b.setEnabled(False)
            b.setCursor(Qt.PointingHandCursor)
        self.btn_live.clicked.connect(lambda: self.cur and self.open_live.emit(self.cur.serial))
        self.btn_clip.clicked.connect(lambda: self.cur and self.find_clip.emit(self.cur.serial, self.cur.when, self.cur))
        self.btn_save.clicked.connect(self._save_pic)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_clip)
        btns.addWidget(self.btn_live)
        btns.addWidget(self.btn_save)
        btns.addStretch(1)
        detail = QFrame()
        detail.setObjectName("card")
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(14, 14, 14, 14)
        dl.setSpacing(10)
        dl.addWidget(self.big, 1)
        dl.addWidget(self.info_title)
        dl.addWidget(self.info)
        dl.addLayout(btns)
        self.cur: Event | None = None
        self.cur_data: bytes | None = None

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(detail)
        split.setSizes([400, 640])
        split.setChildrenCollapsible(False)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 22, 28, 22)
        lay.addLayout(bar)
        lay.addSpacing(10)
        lay.addLayout(chips)
        lay.addSpacing(10)
        lay.addWidget(split, 1)

    # ---- data ---------------------------------------------------------------
    def set_cameras(self, cams) -> None:
        cur = self.cam_box.currentData()
        self.cam_box.blockSignals(True)
        self.cam_box.clear()
        self.cam_box.addItem("All cameras", None)
        for serial in cams:
            self.cam_box.addItem(self.ctx.display_name(serial), serial)
        idx = self.cam_box.findData(cur)
        self.cam_box.setCurrentIndex(max(0, idx))
        self.cam_box.blockSignals(False)

    def on_today(self, events: list[Event]) -> None:
        self.today_events = events
        if self.date.date() == QDate.currentDate():
            self._set_events(events)

    def reload(self) -> None:
        d = self.date.date().toPython()
        if d == dt.date.today() and self.today_events:
            self._set_events(self.today_events)
            return
        self.count.setText("Loading…")
        run_async(lambda: self.ctx.backend.fetch_events(d), self._loaded,
                  lambda e: self.count.setText(f"Couldn't load: {e}"))

    def _loaded(self, events) -> None:
        if self.date.date().toPython() == dt.date.today():
            self.today_events = events
        self._set_events(events)

    def _set_events(self, events: list[Event]) -> None:
        keep = self.cur.key if self.cur else None
        self.base_events = list(events)
        ring = getattr(self.ctx, "ring", None)
        extra = ring.events_for(self.date.date().toPython()) if ring is not None else []
        self.events = sorted(self.base_events + extra, key=lambda e: e.time_ms, reverse=True)
        self._refilter(keep=keep)

    def ring_changed(self) -> None:
        """Ring events arrived: re-merge them with the EZVIZ events for this day."""
        self._set_events(getattr(self, "base_events", []))

    def _chips_changed(self) -> None:
        self.type_filter = {t for t, b in self.chip_btns.items() if b.isChecked()}
        self._refilter()

    def _refilter(self, *_a, keep: str | None = None) -> None:
        serial = self.cam_box.currentData()
        shown = [e for e in self.events
                 if e.category in self.type_filter and (serial is None or e.serial == serial)
                 and not self.ctx.cfg.cam(e.serial).get("hidden")]
        self.list.blockSignals(True)
        self.list.clear()
        select = None
        total_shown = len(shown)
        keep_ev = next((e for e in shown if keep and e.key == keep), None)
        shown = shown[:300]
        if keep_ev is not None and keep_ev not in shown:
            shown.append(keep_ev)
        for ev in shown:
            item = QListWidgetItem()
            row = EventRow(self.ctx, ev)
            item.setSizeHint(row.sizeHint())
            item.setData(Qt.UserRole, ev)
            self.list.addItem(item)
            self.list.setItemWidget(item, row)
            if keep and ev.key == keep:
                select = item
        self.list.blockSignals(False)
        if select:
            self.list.setCurrentItem(select)
        day = self.date.date().toPython()
        label = "Today" if day == dt.date.today() else ("Yesterday" if day == dt.date.today() - dt.timedelta(days=1)
                                                        else day.strftime("%A %d %B"))
        more = f" (showing the newest {len(shown)} — filter by camera or type to narrow it down)" \
            if total_shown > len(shown) else ""
        self.count.setText(f"{label} · {total_shown} event{'s' if total_shown != 1 else ''}{more}")
        self.empty.setVisible(not shown)
        self.list.setVisible(bool(shown))
        self.btn_next.setEnabled(day < dt.date.today())
        self._lazy.start()

    def _load_visible(self) -> None:
        vp = self.list.viewport().rect()
        for i in range(self.list.count()):
            item = self.list.item(i)
            rect = self.list.visualItemRect(item)
            if rect.bottom() < vp.top() - 200:
                continue
            if rect.top() > vp.bottom() + 400:
                break
            row: EventRow = self.list.itemWidget(item)
            if row and not row.loaded:
                row.loaded = True
                self.images.get(row.ev, row.set_image)

    # ---- detail ---------------------------------------------------------------
    def _select(self, item, _prev=None) -> None:
        if not item:
            return
        ev: Event = item.data(Qt.UserRole)
        self.cur = ev
        self.cur_data = None
        self.big.setText("Loading picture…")
        for b in (self.btn_live, self.btn_clip, self.btn_save):
            b.setEnabled(True)
        self.btn_save.setEnabled(False)
        ring = ev.serial.startswith("ring-")
        self.btn_clip.setText("  Play Ring recording" if ring else "  Watch CloudPlay clip")
        colour = theme.CATEGORY_COLOURS.get(ev.category, theme.MUTED)
        self.info_title.setText(f"<span style='color:{colour}'>{EVENT_LABELS.get(ev.category)}</span>"
                                f" · {self.ctx.display_name(ev.serial)}")
        info = ev.when.strftime("%A %d %B, %H:%M:%S")
        if ev.detail and ev.detail != ev.title:
            info += f" · {ev.detail}"
        self.info.setText(info)
        self.images.get(ev, lambda data, k=ev.key: self._show_big(k, data))

    def _show_big(self, key: str, data) -> None:
        if not self.cur or self.cur.key != key:
            return
        pm = pixmap_from(data)
        if pm:
            self.cur_data = data
            self._big_pm = pm
            self._fit_big()
            self.btn_save.setEnabled(True)
        else:
            msg = "No picture for this event."
            if self.cur.pic and not self.ctx.cfg.code(self.cur.serial):
                msg = "This picture is encrypted. Unlock the camera on the Live page or in Settings → Cameras."
            self.big.setText(msg)

    def _fit_big(self) -> None:
        pm = getattr(self, "_big_pm", None)
        if pm:
            fit = pm.scaled(self.big.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.big.setPixmap(rounded(fit, fit.size(), 10))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if self.cur_data:
            self._fit_big()

    def _save_pic(self) -> None:
        if not self.cur or not self.cur_data:
            return
        name = f"{self.ctx.display_name(self.cur.serial)}_{self.cur.when:%Y%m%d_%H%M%S}.jpg".replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "Save picture", name, "JPEG (*.jpg)")
        if path:
            with open(path, "wb") as f:
                f.write(self.cur_data)

    def show_event(self, ev: Event) -> None:
        """Jump to a specific event (from a notification)."""
        if self.date.date() != QDate.currentDate():
            self.date.setDate(QDate.currentDate())
        self.cam_box.setCurrentIndex(0)
        for b in self.chip_btns.values():
            b.setChecked(True)
        if ev.key not in {e.key for e in self.events}:
            self.events = [ev] + self.events
        self._refilter(keep=ev.key)
