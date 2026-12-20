"""CloudPlay clips: list, download (decrypted), play, save."""
from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys

from PySide6.QtCore import QDate, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QProgressBar, QStyle,
                               QStyleOptionSlider,
                               QListWidget, QListWidgetItem, QPushButton, QSlider, QSplitter,
                               QStackedLayout, QVBoxLayout, QWidget)

from . import theme
from .backend import CloudClip
from .config import clips_dir
from .live import Context
from .workers import run_async


def _fmt_size(n: int) -> str:
    if n <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _fmt_dur(s: int) -> str:
    return f"{s // 60}:{s % 60:02d}" if s else ""


class SeekSlider(QSlider):
    """A time bar you can click anywhere on to jump there."""
    jumped = Signal(int)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
            handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            x = e.position().x() if hasattr(e, "position") else e.x()
            span = max(1, groove.width() - handle.width())
            val = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(),
                                                 int(x - groove.x() - handle.width() / 2), span)
            self.setValue(val)
            self.jumped.emit(val)
            e.accept()
            super().mousePressEvent(e)  # lets you keep dragging from there
            return
        super().mousePressEvent(e)


class ClipRow(QWidget):
    def __init__(self, c: CloudClip):
        super().__init__()
        ico = QLabel(theme.glyph("play"))
        ico.setFont(theme.icon_font(12))
        ico.setFixedSize(34, 34)
        ico.setAlignment(Qt.AlignCenter)
        ico.setStyleSheet(f"background: {theme.PANEL2}; border-radius: 17px; color: {theme.ACCENT};")
        t = QLabel(f"{c.start:%H:%M:%S}" if c.start else str(c.seq_id))
        t.setStyleSheet("font-weight: 600; font-size: 10.5pt;")
        if c.raw.get("_open"):
            sub_text = "Event recording (via developer key)"
        elif c.raw.get("_local"):
            sub_text = "Alert picture (video not available yet)" if c.raw.get("_picture") else "Alert video"
        else:
            sub_text = " · ".join(x for x in (f"{_fmt_dur(c.duration_s)} long" if c.duration_s else "",
                                              _fmt_size(c.size)) if x)
        sub = QLabel(sub_text)
        sub.setObjectName("sub")
        col = QVBoxLayout()
        col.setSpacing(1)
        col.addWidget(t)
        col.addWidget(sub)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(10)
        lay.addWidget(ico)
        lay.addLayout(col, 1)


class ClipsView(QWidget):
    def __init__(self, ctx: Context):
        super().__init__()
        self.ctx = ctx
        self.setObjectName("page")
        self.all_clips: list[CloudClip] = []
        self.current: CloudClip | None = None
        self.current_file = None
        self._pending_find = None
        self._downloading = None  # temp-file stem of the clip being downloaded
        self._last_saved = None

        title = QLabel("CloudPlay")
        title.setObjectName("h1")
        self.status = QLabel("Pick a camera and a day, then press Load clips.")
        self.status.setObjectName("sub")
        tcol = QVBoxLayout()
        tcol.setSpacing(0)
        tcol.addWidget(title)
        tcol.addWidget(self.status)
        self.cam_box = QComboBox()
        self.cam_box.setMinimumWidth(170)
        self.cam_box.activated.connect(lambda _i: self.load())
        self.date = theme.DatePicker(QDate.currentDate())
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("ddd d MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        self.date.dateChanged.connect(self._day_changed)
        self.btn_load = QPushButton("  Load clips")
        self.btn_load.setObjectName("primary")
        theme.set_icon(self.btn_load, "refresh", "white", 13)
        self.btn_load.clicked.connect(self.load)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addLayout(tcol)
        bar.addStretch(1)
        self.btn_prev = theme.icon_button("chevron_left", "Previous day", size=34, px=13, obj="ghost")
        self.btn_next = theme.icon_button("chevron_right", "Next day", size=34, px=13, obj="ghost")
        self.btn_prev.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(-1)))
        self.btn_next.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(1)))
        self.btn_today = QPushButton("Today")
        self.btn_today.clicked.connect(lambda: self.date.setDate(QDate.currentDate()))
        bar.addWidget(self.cam_box)
        bar.addSpacing(6)
        bar.addWidget(self.btn_prev)
        bar.addWidget(self.date)
        bar.addWidget(self.btn_next)
        bar.addWidget(self.btn_today)
        bar.addSpacing(6)
        bar.addWidget(self.btn_load)

        self.list = QListWidget()
        self.list.setSpacing(1)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.itemClicked.connect(self._open_item)
        self.list.setMinimumWidth(260)

        # player card
        self.video = QVideoWidget()
        self.video.setStyleSheet("background: black;")
        self.player = None
        self.audio = None
        self._after_load = None
        self._stream_fallback = None
        self._new_player()
        self.cleanup_temp(retry=False)  # leftovers from last time
        self.overlay = QLabel()
        self.overlay.setAlignment(Qt.AlignCenter)
        self.overlay.setWordWrap(True)
        self.overlay.setStyleSheet(f"background: #0b0d10; color: {theme.MUTED}; border-radius: 10px;")
        self.overlay.setText("Choose a clip from the list to play it")
        self.screen = QStackedLayout()
        self.screen.addWidget(self.overlay)
        self.screen.addWidget(self.video)
        screen_w = QWidget()
        screen_w.setLayout(self.screen)
        self.slider = SeekSlider(Qt.Horizontal)
        self.slider.setCursor(Qt.PointingHandCursor)
        self.slider.sliderMoved.connect(self._slider_moved)
        self.slider.sliderReleased.connect(lambda: self.seek(self.slider.value()))
        self.slider.jumped.connect(self.seek)
        self._stream = None   # {"clip", "total_ms", "offset_ms"} while streaming a recording
        self.time_lbl = QLabel("0:00 / 0:00")
        self.time_lbl.setObjectName("sub")
        self.btn_play = theme.text_button("play", "Play", "Play / pause", height=34, px=14)
        self.btn_play.setMinimumWidth(84)
        self.btn_play.clicked.connect(self._toggle)
        self.btn_back = theme.text_button("chevron_left", "10 s", "Back 10 seconds", height=34)
        self.btn_back.clicked.connect(lambda: self.seek(max(0, self.position_ms() - 10_000)))
        self.btn_fwd = theme.text_button("chevron_right", "10 s", "Forward 10 seconds", height=34)
        self.btn_fwd.setLayoutDirection(Qt.RightToLeft)  # arrow after the words
        self.btn_fwd.clicked.connect(lambda: self.seek(self.position_ms() + 10_000))
        self.speed = QComboBox()
        for sp in ("0.5×", "1×", "2×", "4×", "8×"):
            self.speed.addItem(sp, float(sp[:-1]))
        self.speed.setCurrentIndex(1)
        self.speed.setToolTip("Playback speed")
        self.speed.currentIndexChanged.connect(lambda _i: self.player.setPlaybackRate(self.speed.currentData()))  # noqa
        self.btn_save = theme.text_button("save", "Save", "Save this clip to keep it", height=34)
        self.btn_save.clicked.connect(self._save)
        self.btn_folder = theme.text_button("folder", "Saved clips", "Open the folder of saved clips", height=34)
        self.btn_folder.clicked.connect(self._open_folder)
        ctl = QHBoxLayout()
        ctl.setSpacing(6)
        ctl.addWidget(self.btn_back)
        ctl.addWidget(self.btn_play)
        ctl.addWidget(self.btn_fwd)
        ctl.addWidget(self.slider, 1)
        ctl.addWidget(self.time_lbl)
        ctl.addSpacing(6)
        ctl.addWidget(self.speed)
        ctl.addWidget(self.btn_save)
        ctl.addWidget(self.btn_folder)
        right = QFrame()
        right.setObjectName("card")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(14, 14, 14, 12)
        rl.setSpacing(10)
        rl.addWidget(screen_w, 1)
        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setTextVisible(False)
        self.prog_bar.setFixedHeight(6)
        self.prog_bar.setStyleSheet(
            f"QProgressBar {{ background: {theme.PANEL3}; border: none; border-radius: 3px; }}"
            f"QProgressBar::chunk {{ background: {theme.ACCENT}; border-radius: 3px; }}")
        self.prog_lbl = QLabel()
        self.prog_lbl.setObjectName("sub")
        self.prog_lbl.setStyleSheet("font-size: 9pt;")
        prow = QVBoxLayout()
        prow.setSpacing(3)
        prow.addWidget(self.prog_lbl)
        prow.addWidget(self.prog_bar)
        self.prog_box = QWidget()
        self.prog_box.setLayout(prow)
        self.prog_box.hide()
        rl.addWidget(self.prog_box)
        rl.addLayout(ctl)
        self._prog: dict | None = None    # updated from worker threads, drawn by a timer
        from PySide6.QtCore import QTimer as _QT
        self._prog_timer = _QT(self, interval=250, timeout=self._draw_progress)

        split = QSplitter()
        split.addWidget(self.list)
        split.addWidget(right)
        split.setSizes([300, 740])
        split.setChildrenCollapsible(False)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 22, 28, 22)
        lay.addLayout(bar)
        lay.addSpacing(14)
        lay.addWidget(split, 1)

    def set_cameras(self, cams) -> None:
        cur = self.cam_box.currentData()
        self.cam_box.clear()
        for serial in cams:
            if not self.ctx.cfg.cam(serial).get("hidden") and not str(serial).startswith("ring-"):
                self.cam_box.addItem(self.ctx.display_name(serial), serial)
        idx = self.cam_box.findData(cur)
        if idx >= 0:
            self.cam_box.setCurrentIndex(idx)

    # ---- listing --------------------------------------------------------------
    def load(self) -> None:
        serial = self.cam_box.currentData()
        if not serial:
            return
        self.status.setText("Asking EZVIZ for clips…")
        self.btn_load.setEnabled(False)
        channel = int(self.ctx.cfg.cam(serial).get("channel", 1))
        day = self.date.date().toPython()
        self.status.setText(f"Loading clips for {day:%a %d %b}…")
        run_async(lambda: self.ctx.backend.list_cloud_clips(serial, channel, limit=20, day=day),
                  self._loaded, self._load_failed)

    def _day_changed(self, *_a) -> None:
        if self._pending_find:
            return  # find() sets the day and loads itself
        day = self.date.date().toPython()
        have = [c for c in self.all_clips if c.start]
        if have and min(c.start for c in have).date() <= day:
            self._refilter()  # already loaded far enough back
        elif self.cam_box.currentData():
            self.load()

    def _loaded(self, clips) -> None:
        self.btn_load.setEnabled(True)
        self.all_clips = clips
        self._refilter()
        if self._pending_find:
            self._select_near(*self._pending_find)
            self._pending_find = None
            self._pending_ev = None

    def _load_failed(self, err: str) -> None:
        self.btn_load.setEnabled(True)
        self._pending_find = None
        self.status.setText(f"Couldn't list clips: {err}")

    def _refilter(self, *_a) -> None:
        day = self.date.date().toPython()
        shown = [c for c in self.all_clips if c.start is None or c.start.date() == day]
        self.list.clear()
        for c in shown:
            item = QListWidgetItem()
            row = ClipRow(c)
            item.setSizeHint(row.sizeHint())
            item.setData(Qt.UserRole, c)
            self.list.addItem(item)
            self.list.setItemWidget(item, row)
        if self.all_clips:
            days = sorted({c.start.date() for c in self.all_clips if c.start})
            rng = f" (cloud has {days[0]:%d %b} – {days[-1]:%d %b})" if days else ""
            self.status.setText(f"{len(shown)} clip{'s' if len(shown) != 1 else ''} on this day{rng}")
        else:
            self.status.setText("No CloudPlay clips found for this camera")

    # ---- open from an event -----------------------------------------------------
    def find(self, serial: str, when: dt.datetime, ev=None) -> None:
        self._pending_ev = ev
        if ev is not None:
            from .config import log
            ext = ev.raw.get("ext") if isinstance(ev.raw.get("ext"), dict) else {}
            log(f"event→clip {serial} {when}: event fields {sorted(ev.raw.keys())}; "
                f"ext fields {sorted(ext.keys())}; subType={ev.raw.get('subType')} "
                f"alarmType={ext.get('alarmType')}")
        idx = self.cam_box.findData(serial)
        if idx >= 0:
            self.cam_box.setCurrentIndex(idx)
        self._pending_find = (serial, when)
        self.date.setDate(QDate(when.year, when.month, when.day))
        # always refresh: a clip for a recent event won't be in an older list yet
        self.current = None
        self.player.stop()
        self.screen.setCurrentWidget(self.overlay)
        self.overlay.setText(f"Finding the clip for {self.ctx.display_name(serial)} at {when:%H:%M:%S}…")
        self._pending_find = (serial, when)
        self.load()

    def _select_near(self, serial: str, when: dt.datetime) -> None:
        best, best_gap = None, None
        for i in range(self.list.count()):
            c: CloudClip = self.list.item(i).data(Qt.UserRole)
            if not c.start:
                continue
            end = c.end or c.start
            if c.start - dt.timedelta(seconds=10) <= when <= end + dt.timedelta(seconds=5):
                gap = 0.0
            else:
                gap = min(abs((c.start - when).total_seconds()), abs((end - when).total_seconds()))
                if c.start < when:
                    gap += 30  # prefer the clip that starts after the event
            if best_gap is None or gap < best_gap:
                best, best_gap = i, gap
        if best is not None and best_gap <= 180:
            item = self.list.item(best)
            self.list.setCurrentItem(item)
            self.list.scrollToItem(item)
            self._open_item(item)
        elif getattr(self, "_pending_ev", None) is not None and self._try_event_clip(self._pending_ev):
            pass
        else:
            self.status.setText("No CloudPlay clip for that event")
            self.overlay.setText(f"No CloudPlay clip found around {when:%H:%M:%S}.\n"
                                 "EZVIZ can take a minute to upload a new clip — try again shortly, "
                                 "or pick one from the list.")

    def _try_event_clip(self, ev) -> bool:
        """EZVIZ only lists its newest 20 clips; for older events, ask for the
        event's time window directly."""
        from .config import log
        ext = ev.raw.get("ext") if isinstance(ev.raw.get("ext"), dict) else {}
        log(f"event clip attempt {ev.serial} {ev.when}: " + ", ".join(
            f"{k}={ext.get(k)!r}" for k in ("isCloud", "isVideo", "recState", "preTime", "delayTime",
                                            "withTinyVideo", "rawid")))
        self._pending_ev = None
        api = getattr(self.ctx, "openapi", None)
        if api is not None and api.configured:
            def secs(v, d):
                try:
                    n = int(float(v))
                except (TypeError, ValueError):
                    return d
                return n / 1000 if n > 600 else n
            start = ev.when - dt.timedelta(seconds=secs(ext.get("preTime"), 5) + 2)
            end = ev.when + dt.timedelta(seconds=max(25, secs(ext.get("delayTime"), 25)) + 5)
            clip = CloudClip(serial=ev.serial, seq_id="open", start=start, end=end, size=0, cover="",
                             raw={"_open": True, "startTime": f"open-{ev.key}", "_event": ev})
            item = self._insert_clip_item(clip)
            self.list.setCurrentItem(item)
            self.list.scrollToItem(item)
            self._show_open(clip)
            return True
        if str(ext.get("isCloud")) == "0":
            # no CloudPlay recording for this alert: use the short video attached to it
            self.overlay.setText(f"Fetching the video for the {ev.when:%H:%M:%S} alert…\n"
                                 "This can take up to a minute the first time.")
            out = clips_dir()
            run_async(lambda: self.ctx.backend.event_video(ev, out),
                      lambda path, e=ev: self._event_video_ready(e, path),
                      lambda err, e=ev: self._event_video_ready(e, None, err))
            return True
        self.overlay.setText(f"Looking further back in EZVIZ's cloud for {ev.when:%H:%M:%S}…")
        known = list(self.all_clips)
        run_async(lambda: self.ctx.backend.event_clip(ev, known),
                  lambda clip, e=ev: self._event_clip_ready(e, clip),
                  lambda err, e=ev: self._event_clip_ready(e, None, err))
        return True

    def _event_video_ready(self, ev, path, err: str = "") -> None:
        if not path:
            self.status.setText("No video for that event")
            self.overlay.setPixmap(QPixmap())
            self.overlay.setText(f"EZVIZ has no CloudPlay recording for the {ev.when:%H:%M:%S} alert."
                                 + (f"\n{err}" if err else ""))
            return
        is_pic = path.suffix.lower() in (".jpg", ".jpeg", ".png")
        clip = CloudClip(serial=ev.serial, seq_id="alert", start=ev.when, end=None, size=path.stat().st_size,
                         cover="", raw={"_local": str(path), "_picture": is_pic, "startTime": f"alert-{ev.key}"})
        item = self._insert_clip_item(clip)
        self.list.setCurrentItem(item)
        self.list.scrollToItem(item)
        self._show_local(clip)

    def _insert_clip_item(self, clip: CloudClip):
        """Add a clip to the list in time order (newest first) and return its item."""
        for i in range(self.list.count()):
            c = self.list.item(i).data(Qt.UserRole)
            if getattr(c, "key", None) == clip.key:
                return self.list.item(i)
        item = QListWidgetItem()
        row = ClipRow(clip)
        item.setSizeHint(row.sizeHint())
        item.setData(Qt.UserRole, clip)
        pos = self.list.count()
        for i in range(self.list.count()):
            c = self.list.item(i).data(Qt.UserRole)
            if c.start and clip.start and c.start < clip.start:
                pos = i
                break
        self.list.insertItem(pos, item)
        self.list.setItemWidget(item, row)
        return item

    def _show_open(self, clip: CloudClip) -> None:
        """Stream CloudPlay video for a time window via the developer API."""
        self.current = clip
        self.current_file = None
        self.player.stop()
        self.screen.setCurrentWidget(self.overlay)
        self.overlay.setPixmap(QPixmap())
        self.overlay.setText(f"Opening the CloudPlay recording from {clip.start:%H:%M:%S}…")
        api = self.ctx.openapi
        serial = clip.serial
        channel = int(self.ctx.cfg.cam(serial).get("channel", 1))
        code = self.ctx.cfg.code(serial)

        out = clips_dir() / f"{serial}_{clip.start:%Y%m%d_%H%M%S}_cloudrec.mp4"
        wrong = clips_dir() / f"{serial}_{clip.start:%Y%m%d_%H%M%S}_recording.mp4"
        try:
            wrong.unlink(missing_ok=True)  # an earlier attempt saved the live stream by mistake
        except OSError:
            pass
        secs = int((clip.end - clip.start).total_seconds()) + 2
        who = f"{self.ctx.display_name(serial)} · {clip.start:%a %d %b, %H:%M:%S}"

        if out.exists() and out.stat().st_size > 2048:  # already saved: instant
            self.current_file = out
            self.screen.setCurrentWidget(self.video)
            self.status.setText(f"Recording · {who}")
            self._stream = None
            self.player.setSource(QUrl.fromLocalFile(str(out)))
            self.player.setPlaybackRate(self.speed.currentData())
            self.player.play()
            return

        def download_then_play(c=clip):
            """Fallback: save the whole recording first, then play it."""
            if c is not self.current:
                return
            self.player.stop()
            self.player.setSource(QUrl())
            self.screen.setCurrentWidget(self.overlay)
            self.overlay.setText(f"Downloading the recording from {c.start:%H:%M:%S}…")
            self.progress_start("Downloading recording", "time", secs, owner=c)

            def fetch():
                from .backend import fetch_stream_to_mp4
                url = api.cloud_playback_url(serial, channel, c.start, c.end, code)
                tmp = out.with_suffix(".part.mp4")
                fetch_stream_to_mp4(url, tmp, secs)
                tmp.replace(out)
                return out

            def saved(path):
                self.progress_done(c)
                if c is not self.current:
                    return
                self._stream = None
                self.current_file = path
                self.screen.setCurrentWidget(self.video)
                self.status.setText(f"Recording · {who}")
                self.player.setSource(QUrl.fromLocalFile(str(path)))
                self.player.setPlaybackRate(self.speed.currentData())
                self.player.play()

            run_async(fetch, saved, failed)

        def got_url(url, c=clip):
            """Relay the stream through FFmpeg: plays in seconds and saves at the same time."""
            if c is not self.current:
                return
            if api.last_start and api.last_start < c.start:
                c.start = api.last_start  # EZVIZ needed an earlier start to find the recording
            from .workers import StreamRelay
            if getattr(self, "_relay", None):
                self._relay.stop()
            from .config import temp_dir
            tmp = temp_dir() / f"stream_{serial}_{c.start:%Y%m%d_%H%M%S}.mp4"
            for old in list(temp_dir().glob("stream_*.mp4")) + list(temp_dir().glob("stream_*.part.mp4")):  # only ever keep the one being watched
                if old != tmp:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            relay = StreamRelay(url, tmp, int((c.end - c.start).total_seconds()) + 2)  # temp copy for seeking
            self._relay = relay
            local = relay.start()
            self._stream_fallback = None  # the copy is the fallback — no second download
            self.progress_start("Loading the full recording (then you can skip around)", "time",
                                int((c.end - c.start).total_seconds()) + 2, owner=c)
            self._stream = {"clip": c, "total_ms": int((c.end - c.start).total_seconds() * 1000),
                            "offset_ms": 0, "temp": tmp, "pending_seek": None}

            def loaded(ok, c=c):
                self.progress_done(c)
                if c is not self.current or not self._stream or self._stream.get("clip") is not c:
                    return
                if not ok:
                    self._stream["copy_failed"] = True
                    if self._stream.get("pending_seek") is not None:
                        self._restart_stream(c)
                    return
                st = self._stream
                pos = st["pending_seek"] if st["pending_seek"] is not None else self.position_ms()
                playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState \
                    or st["pending_seek"] is not None or st.get("ended_early")
                self._stream = None
                self._temp_file = tmp
                # always carry on playing once the full copy takes over; if the stream
                # had already reached the end, start again from the beginning
                import time as _t
                self._switched_at = _t.monotonic()
                self._open_local_at(tmp, max(0, pos), True)
                self.status.setText(f"Recording · {who} · fully loaded — jump anywhere · Save keeps a copy")
            run_async(relay.wait, loaded)
            self.screen.setCurrentWidget(self.video)
            self.status.setText(f"Recording · {who} · streaming from EZVIZ · press Save to keep a copy")
            self.player.setSource(QUrl(local))
            self.player.setPlaybackRate(1.0)
            self.player.play()

        def failed(err, c=clip):
            self.progress_done(c)
            if c is not self.current:
                return
            self.status.setText("Couldn't open the recording")
            self.overlay.setText(f"Couldn't open this recording through the developer API:\n{err}")
            ev = c.raw.get("_event")
            if ev is not None:  # fall back to the alert's own picture
                out_dir = clips_dir()
                run_async(lambda: self.ctx.backend.event_video(ev, out_dir),
                          lambda path, e=ev: self._event_video_ready(e, path) if path else None)

        self.overlay.setText(f"Opening the CloudPlay recording from {clip.start:%H:%M:%S}…")
        run_async(lambda: api.cloud_playback_url(serial, channel, clip.start, clip.end, code), got_url, failed)

    def _show_local(self, clip: CloudClip) -> None:
        """Show a file HomeCam already has: an alert's attached picture or video."""
        from pathlib import Path
        path = Path(clip.raw["_local"])
        self.current = clip
        self.current_file = path
        self.player.stop()
        self.player.setSource(QUrl())  # release any file the player had open
        who = f"{self.ctx.display_name(clip.serial)} · {clip.start:%a %d %b, %H:%M:%S}"
        if clip.raw.get("_picture"):
            from .events import pixmap_from, rounded
            pm = pixmap_from(path.read_bytes())
            self.screen.setCurrentWidget(self.overlay)
            if pm:
                fit = pm.scaled(self.overlay.size() * 0.92, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.overlay.setPixmap(rounded(fit, fit.size(), 10))
            else:
                self.overlay.setText("Couldn't open this alert's picture.")
            self.status.setText(f"Alert picture · {who} · HomeCam could only get the picture for this alert so far")
            return
        self.screen.setCurrentWidget(self.video)
        self.status.setText(f"Alert video · {who}")
        self.overlay.setPixmap(QPixmap())
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.setPlaybackRate(self.speed.currentData())
        self.player.play()

    def _event_clip_ready(self, ev, clip, err: str = "") -> None:
        from .config import log
        if clip is None:
            log(f"event clip attempt: nothing to request ({err})" if err else "event clip attempt: no clip to base the request on")
            self.status.setText("No CloudPlay clip for that event")
            self.overlay.setText(f"Couldn't find the CloudPlay clip for {ev.when:%H:%M:%S}.")
            return
        log(f"event clip attempt: block {clip.seq_id}, window {clip.start:%H:%M:%S}–{clip.end:%H:%M:%S}")
        item = self._insert_clip_item(clip)
        self.list.setCurrentItem(item)
        self.list.scrollToItem(item)
        self._open_item(item)

    # ---- playback ----------------------------------------------------------------
    def _open_item(self, item) -> None:
        clip: CloudClip = item.data(Qt.UserRole)
        if self.current is clip:
            return
        self._stream_fallback = None
        self._stream = None
        self.progress_done()
        if getattr(self, "_temp_file", None):
            self._temp_file = None
            self._new_player()  # let go of the old copy so it can be deleted
        self._temp_file = None
        from PySide6.QtCore import QTimer
        QTimer.singleShot(800, lambda: self.cleanup_temp(keep=getattr(self, "_temp_file", None)))
        if clip.raw.get("_local"):
            self._show_local(clip)
            return
        if clip.raw.get("_open"):
            self._show_open(clip)
            return
        self.overlay.setPixmap(QPixmap())
        self.current = clip
        self.player.stop()
        self.screen.setCurrentWidget(self.overlay)
        self.overlay.setText("Downloading clip…\nThis can take a little while for longer clips.")
        self.status.setText("Downloading clip…")
        channel = int(self.ctx.cfg.cam(clip.serial).get("channel", 1))
        stamp = clip.start.strftime("%Y%m%d_%H%M%S") if clip.start else clip.seq_id
        stem = f"{clip.serial}_{stamp}_{clip.seq_id}"
        kept = clips_dir() / f"{stem}.mp4"
        if kept.exists() and kept.stat().st_size > 0:  # saved earlier: play that, no download
            self._play(clip, kept)
            return
        # watch from the temp folder; it's only kept if Save is pressed
        from .config import temp_dir
        out = temp_dir()
        self._downloading = stem
        self.progress_start("Downloading clip", "bytes", clip.size or 0, owner=clip)
        run_async(lambda: self.ctx.backend.download_cloud_clip(clip, out, channel, self.progress_update),
                  lambda path, c=clip: (self._dl_finished(c), self._play(c, path)),
                  lambda err, c=clip: (self._dl_finished(c), self._dl_failed(c, err)))

    def _dl_finished(self, clip: CloudClip) -> None:
        self.progress_done(clip)
        stamp = clip.start.strftime("%Y%m%d_%H%M%S") if clip.start else clip.seq_id
        if getattr(self, "_downloading", None) == f"{clip.serial}_{stamp}_{clip.seq_id}":
            self._downloading = None

    def _dl_failed(self, clip: CloudClip, err: str) -> None:
        if clip is not self.current:
            return
        self.current = None
        self.status.setText("Download failed")
        self.overlay.setText(f"Couldn't download this clip\n{err}\n\nClick it in the list to try again.")

    def _play(self, clip: CloudClip, path) -> None:
        if clip is not self.current:
            return
        self.current_file = path
        from .config import temp_dir
        if path.parent.resolve() == temp_dir().resolve():
            self._temp_file = path  # deleted when another clip is opened, unless saved
        self.screen.setCurrentWidget(self.video)
        when = f"{clip.start:%a %d %b, %H:%M:%S}" if clip.start else path.name
        self.status.setText(f"Playing {self.ctx.display_name(clip.serial)} · {when}")
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.setPlaybackRate(self.speed.currentData())
        self.player.play()

    def _player_error(self, _e, text: str = "") -> None:
        if self._stream:  # stream hiccup: the full copy takes over when it's ready
            self._stream["ended_early"] = True
            self.status.setText("The stream stopped — carrying on from the full copy as soon as it's ready…")
            return
        fb, self._stream_fallback = self._stream_fallback, None
        if fb is not None:
            fb()  # direct streaming didn't work: download it instead
            return
        self.status.setText(f"Playback error: {text}")

    # ---- progress bar --------------------------------------------------------------
    def progress_start(self, label: str, mode: str, total: float, owner=None) -> None:
        """mode 'bytes': total is the expected size; mode 'time': total is seconds
        (EZVIZ sends recordings in real time, so elapsed time is the progress)."""
        import time as _t
        self._prog = {"label": label, "mode": mode, "total": float(total or 0), "got": 0.0,
                      "start": _t.monotonic(), "owner": owner, "finishing": False}
        self.prog_box.show()
        self._draw_progress()
        self._prog_timer.start()

    def progress_update(self, got: int, total: int = 0) -> None:
        """Safe to call from worker threads."""
        pr = self._prog
        if pr is None:
            return
        if got < 0:
            pr["finishing"] = True
            return
        pr["got"] = float(got)
        if total:
            pr["total"] = float(total)

    def progress_done(self, owner=None) -> None:
        if self._prog is not None and (owner is None or self._prog.get("owner") is owner):
            self._prog = None
            self._prog_timer.stop()
            self.prog_box.hide()

    def _draw_progress(self) -> None:
        import time as _t
        pr = self._prog
        if pr is None:
            self.prog_box.hide()
            self._prog_timer.stop()
            return
        elapsed = _t.monotonic() - pr["start"]
        if pr["finishing"]:
            self.prog_bar.setValue(1000)
            self.prog_lbl.setText(f"{pr['label']} · almost done — preparing the video…")
            return
        if pr["mode"] == "time":
            total = max(1.0, pr["total"])
            frac = min(0.99, elapsed / total)
            left = max(0, int(total - elapsed))
        else:
            total, got = pr["total"], pr["got"]
            if total <= 0:
                frac, left = 0.0, None
            else:
                frac = min(0.99, got / total)
                rate = got / elapsed if elapsed > 0.5 and got > 0 else 0
                left = int((total - got) / rate) if rate else None
        self.prog_bar.setValue(int(frac * 1000))
        if left is None:
            tail = f"{int(elapsed)} s so far"
        elif left <= 0:
            tail = "a moment left"
        else:
            tail = f"about {left} s left"
        self.prog_lbl.setText(f"{pr['label']} · {int(frac * 100)}% · {tail}")

    def _state(self, st=None) -> None:
        if st is None:
            st = self.player.playbackState()
        playing = st == QMediaPlayer.PlaybackState.PlayingState
        if getattr(self, "_icon_playing", None) != playing:
            self._icon_playing = playing
            theme.set_button(self.btn_play, "pause" if playing else "play", "Pause" if playing else "Play", px=14)

    def _toggle(self) -> None:
        if not self._stream and self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
            self.player.setPosition(0)
            self.player.play()
            return
        if self._stream and self.player.mediaStatus() in (QMediaPlayer.MediaStatus.EndOfMedia,
                                                          QMediaPlayer.MediaStatus.NoMedia):
            self.seek(0)  # plays from the start once fully loaded
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def position_ms(self) -> int:
        if self._stream:
            return self._stream["offset_ms"] + max(0, self.player.position())
        return self.player.position()

    def duration_ms(self) -> int:
        if self._stream:
            return self._stream["total_ms"]
        return max(0, self.player.duration())

    def _pos(self, _ms: int) -> None:
        self._state()  # keep the play/pause icon honest, even across player swaps
        pos, dur = self.position_ms(), self.duration_ms()
        if self._stream:
            self.slider.setRange(0, dur)
        if not self.slider.isSliderDown():
            self.slider.setValue(min(pos, dur) if dur else pos)
        self.time_lbl.setText(f"{_fmt_dur(pos // 1000) or '0:00'} / {_fmt_dur(dur // 1000) or '0:00'}")

    def _dur(self, ms: int) -> None:
        if not self._stream:
            self.slider.setRange(0, ms)

    def _slider_moved(self, value: int) -> None:
        if self._stream:  # just preview the time while dragging; jump on release
            self.time_lbl.setText(f"{_fmt_dur(value // 1000) or '0:00'} / {_fmt_dur(self.duration_ms() // 1000)}")
        else:
            self.player.setPosition(value)

    def seek(self, ms: int) -> None:
        """Jump to ms from the start of the current clip or recording."""
        if not self._stream:
            self.player.setPosition(max(0, ms))
            return
        total = self._stream["total_ms"]
        ms = max(0, min(ms, total - 500))
        if self._stream.get("copy_failed"):
            self._restart_stream(self._stream["clip"])  # no copy to jump in: play it again from the start
            return
        self._stream["pending_seek"] = ms
        self.slider.setValue(ms)
        self.status.setText(f"Will jump to {_fmt_dur(ms // 1000) or '0:00'} as soon as the recording has "
                            f"finished loading (EZVIZ sends it in real time)…")

    def cleanup_temp(self, keep=None, retry: bool = True) -> None:
        """Delete temporary recording copies (except `keep`). Files the player
        still has open are retried shortly after."""
        from .config import temp_dir
        from PySide6.QtCore import QTimer
        locked = False
        busy = getattr(self, "_downloading", None) if retry else None
        for f in temp_dir().glob("*"):
            if keep is not None and f == keep:
                continue
            if busy and f.name.startswith(busy):
                continue  # the clip that's downloading right now
            try:
                f.unlink()
            except OSError:
                locked = True
        if locked and retry:
            QTimer.singleShot(2500, lambda k=keep: self.cleanup_temp(k, retry=False))

    def _new_player(self) -> None:
        """A fresh media player. Used when switching from a network stream to a
        file: reusing the same player after a stream ends can leave it stuck."""
        old = self.player
        if old is not None:
            for sig in (old.positionChanged, old.durationChanged, old.playbackStateChanged,
                        old.mediaStatusChanged, old.errorOccurred):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            old.stop()
            old.setVideoOutput(None)
            old.setSource(QUrl())
            old.deleteLater()
        self.player = QMediaPlayer(self)
        vol = self.audio.volume() if self.audio is not None else 1.0
        self.audio = QAudioOutput(self)
        self.audio.setVolume(vol)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self._pos)
        self.player.durationChanged.connect(self._dur)
        self.player.playbackStateChanged.connect(self._state)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.errorOccurred.connect(self._player_error)
        if hasattr(self, "speed"):
            self.player.setPlaybackRate(self.speed.currentData())

    def _open_local_at(self, path, pos_ms: int, play: bool) -> None:
        """Switch to a local file with a brand-new player, then jump/play once
        it has actually opened."""
        self._new_player()
        self._after_load = (int(pos_ms), bool(play))
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.screen.setCurrentWidget(self.video)
        if play:
            self.player.play()  # same as normal clips: Windows starts it as soon as it's ready
        # belt and braces: if the "opened" signal never comes, apply the jump anyway
        from PySide6.QtCore import QTimer
        QTimer.singleShot(1500, self._apply_after_load)

    def _apply_after_load(self) -> None:
        pending, self._after_load = self._after_load, None
        if not pending:
            return
        pos, play = pending
        if pos > 0 and abs(int(self.player.position() or 0) - pos) > 1500:
            self.player.setPosition(pos)
        if play and self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self.player.play()

    def _on_media_status(self, status) -> None:
        import time as _t
        if (not self._stream and status == QMediaPlayer.MediaStatus.EndOfMedia
                and _t.monotonic() - getattr(self, "_switched_at", 0) < 4):
            # the stream had already reached the very end: play the full copy from the start
            self._switched_at = 0
            self.player.setPosition(0)
            self.player.play()
            return
        if self._stream and status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._stream["ended_early"] = True
            self.status.setText("Loading the rest of the recording — it'll carry on in a moment…")
        if getattr(self, "_after_load", None) and status in (QMediaPlayer.MediaStatus.LoadedMedia,
                                                            QMediaPlayer.MediaStatus.BufferedMedia,
                                                            QMediaPlayer.MediaStatus.BufferingMedia):
            self._apply_after_load()

    def _restart_stream(self, c: CloudClip) -> None:
        self.status.setText("Couldn't keep a copy to jump around in — playing the recording again from the start")
        self.current = None
        self._show_open(c)

    def _stream_from(self, c: CloudClip, offset_ms: int) -> None:
        """(Re)start a streamed recording at offset_ms — EZVIZ starts a fresh
        stream from that moment, like the app's timeline."""
        api = self.ctx.openapi
        serial = c.serial
        channel = int(self.ctx.cfg.cam(serial).get("channel", 1))
        code = self.ctx.cfg.code(serial)
        start = c.start + dt.timedelta(milliseconds=offset_ms)
        secs = max(1, int((c.end - start).total_seconds()) + 2)
        who = f"{self.ctx.display_name(serial)} · {c.start:%a %d %b, %H:%M:%S}"
        self._seek_gen = getattr(self, "_seek_gen", 0) + 1
        gen = self._seek_gen

        def got(url):
            if c is not self.current or gen != self._seek_gen:
                return
            from .workers import StreamRelay
            if getattr(self, "_relay", None):
                self._relay.stop()
            relay = StreamRelay(url, None, secs)
            self._relay = relay
            self._stream = {"clip": c, "total_ms": self._stream["total_ms"] if self._stream else
                            int((c.end - c.start).total_seconds() * 1000), "offset_ms": offset_ms}
            self.screen.setCurrentWidget(self.video)
            self.status.setText(f"Recording · {who} · streaming · press Save to keep a copy")
            self.player.setSource(QUrl(relay.start()))
            self.player.setPlaybackRate(1.0)
            self.player.play()

        def bad(err):
            if c is self.current and gen == self._seek_gen:
                self.status.setText(f"Couldn't jump there: {err}")

        run_async(lambda: api.cloud_playback_url(serial, channel, start, c.end, code), got, bad)

    def _save(self) -> None:
        c = self.current
        temp = getattr(self, "_temp_file", None)
        if not self.current_file and c is not None and c.raw.get("_open"):
            if self._stream and self._stream.get("temp") and self._stream["temp"].exists():
                temp = self._stream["temp"]
            if temp and temp.exists() and (not self._stream or self._stream.get("temp") == temp):
                name = f"{self.ctx.display_name(c.serial)}_{c.start:%Y%m%d_%H%M%S}.mp4".replace(" ", "_")
                path, _ = QFileDialog.getSaveFileName(self, "Save recording", str(clips_dir() / name), "Video (*.mp4)")
                if path:
                    from pathlib import Path
                    shutil.copyfile(temp, path)
                    self._last_saved = Path(path)
                    self.status.setText(f"Saved {os.path.basename(path)}")
                return
            self._save_stream(c)
            return
        if not self.current_file:
            return
        src = self.current_file
        c = self.current
        when = f"{c.start:%Y%m%d_%H%M%S}" if c is not None and c.start else src.stem.split('_', 1)[-1]
        name = f"{self.ctx.display_name(c.serial if c else '')}_{when}{src.suffix}".replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "Save clip", str(clips_dir() / name), f"Video (*{src.suffix})")
        if path:
            from pathlib import Path
            shutil.copyfile(src, path)
            self._last_saved = Path(path)
            self.status.setText(f"Saved {os.path.basename(path)}")

    def _save_stream(self, c: CloudClip) -> None:
        """Download a streamed recording to a file the user picks."""
        name = f"{self.ctx.display_name(c.serial)}_{c.start:%Y%m%d_%H%M%S}.mp4".replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "Save recording", str(clips_dir() / name), "Video (*.mp4)")
        if not path:
            return
        from pathlib import Path
        target = Path(path)
        serial = c.serial
        channel = int(self.ctx.cfg.cam(serial).get("channel", 1))
        code = self.ctx.cfg.code(serial)
        secs = int((c.end - c.start).total_seconds()) + 2
        api = self.ctx.openapi
        self.btn_save.setEnabled(False)
        self.status.setText("Saving the recording…")
        owner = object()
        self.progress_start("Saving recording", "time", secs, owner=owner)

        def work():
            from .backend import fetch_stream_to_mp4
            url = api.cloud_playback_url(serial, channel, c.start, c.end, code)
            tmp = target.with_suffix(".part.mp4")
            fetch_stream_to_mp4(url, tmp, secs)
            tmp.replace(target)
            return target

        def done(p):
            self.progress_done(owner)
            self.btn_save.setEnabled(True)
            self.status.setText(f"Saved {p.name}")
            if c is self.current:
                self.current_file = p

        def bad(e):
            self.progress_done(owner)
            self.btn_save.setEnabled(True)
            self.status.setText(f"Couldn't save: {e}")

        run_async(work, done, bad)

    def _open_folder(self) -> None:
        d = clips_dir()
        from .config import temp_dir
        target = None
        for f in (self.current_file, getattr(self, "_last_saved", None)):
            if f and f.exists() and f.parent.resolve() != temp_dir().resolve():
                target = f  # highlight a saved clip, never a temporary one
                break
        if sys.platform.startswith("win") and target:
            subprocess.Popen(["explorer", "/select,", str(target)])  # highlight the playing clip
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(d))) and sys.platform.startswith("win"):
            os.startfile(str(d))  # type: ignore[attr-defined]

    def shutdown(self) -> None:
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except RuntimeError:
            pass
        self.cleanup_temp(retry=False)

    def release(self) -> None:
        """Leaving the page: unload the clip so its decoder memory is freed."""
        self._stream = None
        if getattr(self, "_relay", None):
            self._relay.stop()
            self._relay = None
        self._new_player()
        self.current = None
        self.current_file = None
        self.screen.setCurrentWidget(self.overlay)
        self.overlay.setPixmap(QPixmap())
        self.overlay.setText("Choose a clip from the list to play it")

    def pause(self) -> None:
        self.player.pause()
