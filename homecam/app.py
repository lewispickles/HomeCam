"""Main window, tray icon and start-up."""
from __future__ import annotations

import sys
import time

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QAction
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QMainWindow,
                               QMenu, QMessageBox, QPushButton, QStackedWidget, QSystemTrayIcon,
                               QVBoxLayout, QWidget)

from . import theme
from .backend import EzvizBackend, Event
from .clips import ClipsView
from .config import Config, log
from .events import EventsView, ImageCache
from .live import CameraWindow, Context, LiveView
from .notify import Notifier
from .settings import SettingsView
from .workers import CloudProxies, EventPoller, run_async

DEFENCE_MODES = [("Home", "HOME_MODE"), ("Away", "AWAY_MODE")]


class MainWindow(QMainWindow):
    def __init__(self, ctx: Context, start_hidden: bool = False):
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle("HomeCam")
        self.setWindowIcon(theme.app_icon())
        self.popouts: dict[str, CameraWindow] = {}
        self.pip = None  # the one picture-in-picture window (holds any number of cameras)
        self.poller: EventPoller | None = None
        self._quitting = False

        # Ring doorbell (optional): created first so every page can show its events
        from .ring import Chime, RingService
        ctx.ring = RingService(ctx.cfg, self)
        ctx.chime = Chime(ctx.cfg, self)

        self.images = ImageCache(ctx)
        self.live = LiveView(ctx)
        self.events = EventsView(ctx, self.images)
        self.clips = ClipsView(ctx)
        self.settings = SettingsView(ctx)

        self.pages = QStackedWidget()
        for p in (self.live, self.events, self.clips, self.settings):
            self.pages.addWidget(p)

        # sidebar ----------------------------------------------------------------
        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(232)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 18, 14, 16)
        sl.setSpacing(4)
        logo = QLabel()
        logo.setPixmap(theme.app_icon().pixmap(30, 30))
        brand = QLabel("HomeCam")
        brand.setObjectName("brand")
        brow = QHBoxLayout()
        brow.setContentsMargins(6, 0, 0, 0)
        brow.addWidget(logo)
        brow.addSpacing(6)
        brow.addWidget(brand)
        brow.addStretch(1)
        sl.addLayout(brow)
        sl.addSpacing(20)
        self.nav = QButtonGroup(self)
        self.nav_btns = []
        for i, (label, ic, page) in enumerate((("Live", "live", self.live), ("Events", "events", self.events),
                                               ("CloudPlay", "cloud", self.clips),
                                               ("Settings", "settings", self.settings))):
            b = QPushButton(f"   {label}")
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            theme.set_icon(b, ic, theme.MUTED, 16)
            b._icon_name = ic
            self.nav.addButton(b, i)
            self.nav_btns.append(b)
            sl.addWidget(b)
        self.nav.idClicked.connect(self.go)
        sl.addStretch(1)

        # security mode (Home / Away)
        mode_lbl = QLabel("SECURITY MODE")
        mode_lbl.setStyleSheet(f"color: {theme.MUTED}; font-size: 8pt; font-weight: 600; letter-spacing: 1px;")
        sl.addWidget(mode_lbl)
        seg, self.mode_btns = theme.segmented([(m, l) for l, m in DEFENCE_MODES], "",
                                              lambda m: self.set_mode(m, dict((mm, ll) for ll, mm in DEFENCE_MODES)[m]))
        seg.setToolTip("Home: detection alarms off · Away: alarms on")
        sl.addWidget(seg)
        sl.addSpacing(8)
        self.snooze_btn = QPushButton("  Snooze alerts 1 h")
        theme.set_icon(self.snooze_btn, "snooze", px=14)
        self.snooze_btn.setCursor(Qt.PointingHandCursor)
        self.snooze_btn.clicked.connect(self.toggle_snooze)
        sl.addWidget(self.snooze_btn)
        sl.addSpacing(10)

        # connection card
        card = QFrame()
        card.setObjectName("statuscard")
        cl2 = QVBoxLayout(card)
        cl2.setContentsMargins(12, 10, 12, 10)
        cl2.setSpacing(2)
        self.conn_title = QLabel()
        self.conn_title.setStyleSheet("font-weight: 600;")
        self.conn_sub = QLabel()
        self.conn_sub.setObjectName("sub")
        self.conn_sub.setStyleSheet("font-size: 9pt;")
        self.conn_sub.setWordWrap(True)
        cl2.addWidget(self.conn_title)
        cl2.addWidget(self.conn_sub)
        sl.addWidget(card)
        self.set_connection("idle", "Not connected", "Sign in under Settings")

        central = QWidget()
        cl = QHBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(side)
        cl.addWidget(self.pages, 1)
        self.setCentralWidget(central)
        self.status = self.statusBar()

        # tray ---------------------------------------------------------------------
        self.tray = QSystemTrayIcon(theme.app_icon(), self)
        self.tray.setToolTip("HomeCam")
        self.tray.activated.connect(self._tray_activated)
        self.tray_menu = QMenu()
        self.tray.setContextMenu(self.tray_menu)
        self._build_tray_menu()
        self.tray.show()
        self.notifier = Notifier(ctx, self.images, self.tray, self.open_event, self.open_live)

        # wiring ---------------------------------------------------------------------
        self.live.popout_requested.connect(self.open_popout)
        self.live.pip_requested.connect(self.open_pip)
        self.events.open_live.connect(self.open_live)
        self.events.find_clip.connect(self.find_clip)
        self.settings.signed_in.connect(self.after_sign_in)
        self.settings.signed_out.connect(self.after_sign_out)
        self.settings.cameras_changed.connect(self.cameras_changed)
        self.settings.test_notification.connect(self.notifier.test)

        self.cam_timer = QTimer(self, interval=5 * 60_000, timeout=self.refresh_cameras)
        self.snooze_timer = QTimer(self, interval=30_000, timeout=self._update_snooze)
        self.snooze_timer.start()
        self._update_snooze()

        geo = ctx.cfg.get("window")
        if geo:
            self.setGeometry(*geo)
        else:
            self.resize(1280, 800)
        self.go(0)
        if not start_hidden:
            self.show()
        theme.dark_titlebar(self)
        QTimer.singleShot(50, self.startup)

        # updates from GitHub: shortly after start, then every few hours (at most daily)
        self._update_rel = None
        self._update_busy = False
        ctx.check_updates = self.check_for_updates
        QTimer.singleShot(15_000, lambda: self._auto_update_check(at_start=True))
        QTimer.singleShot(4_000, self._confirm_update)
        self.upd_timer = QTimer(self, interval=3 * 3600_000, timeout=self._auto_update_check)
        self.upd_timer.start()

    def set_connection(self, state: str, title: str, sub: str = "") -> None:
        colour = {"ok": theme.OK, "busy": theme.WARN, "error": theme.DANGER}.get(state, theme.MUTED)
        self.conn_title.setText(f"<span style='color:{colour}'>●</span>&nbsp; {title}")
        self.conn_sub.setText(sub)
        self.conn_sub.setVisible(bool(sub))

    # ---- start-up / sign-in ------------------------------------------------------
    def _wire_ring(self) -> None:
        r = self.ctx.ring
        r.devices_changed.connect(self._ring_devices)
        r.events_changed.connect(self.events.ring_changed)
        r.new_events.connect(self.on_new_events)
        r.doorbell_pressed.connect(lambda _s: self.ctx.chime.play())
        r.image_ready.connect(lambda key: self.images.ring_ready(key))
        r.recording_ready.connect(self._ring_recording)
        r.recording_failed.connect(lambda ev, why: (self.status.showMessage(f"Ring recording: {why}"),
                                                    QMessageBox.information(self, "Ring recording", why)))
        r.state.connect(lambda kind, msg: self.status.showMessage(f"Ring: {msg}") if kind != "needs_code" else None)
        r.start()

    def _ring_devices(self) -> None:
        """Ring doorbells join the camera list (grid, windows, PiP, tray, alert rules)."""
        from .backend import Camera
        b = self.ctx.backend
        new = {s: Camera(serial=s, name=d["name"], online=True, category="RING " + str(d.get("model") or ""))
               for s, d in self.ctx.ring.devices.items()}
        for s in list(b.extra_cameras):
            if s not in new:
                b.cameras.pop(s, None)
        b.extra_cameras = new
        b.cameras.update(new)
        self.cameras_changed()

    def _ring_recording(self, ev, path: str) -> None:
        from .ring_ui import RingClipWindow
        self.status.showMessage("Ring recording ready")
        w = RingClipWindow(self.ctx, ev, path)
        self._ring_windows = [x for x in getattr(self, "_ring_windows", []) if _alive(x)] + [w]
        w.show()

    def startup(self) -> None:
        self._wire_ring()
        if not self.ctx.backend.has_token():
            self.status.showMessage("Welcome! Sign in with your EZVIZ account to get started.")
            self.go(3)
            self.show()
            return
        self.status.showMessage("Connecting to EZVIZ…")
        self.set_connection("busy", "Connecting…", "Talking to EZVIZ")

        def work():
            self.ctx.backend.login()
            return self.ctx.backend.load_cameras()

        run_async(work, lambda _c: self.after_sign_in(), self._startup_failed)

    def _startup_failed(self, err: str) -> None:
        self.status.showMessage(f"Couldn't connect: {err}")
        self.set_connection("error", "Not connected", "Open Settings → Account to sign in again")
        self.settings.refresh_account()
        self.go(3)
        self.show()

    def after_sign_in(self) -> None:
        cams = self.ctx.backend.cameras
        self.status.showMessage(f"Connected — {len(cams)} camera(s).")
        self._update_conn_card()
        self.cameras_changed()
        self.settings.reload_cameras()
        if self.poller is None:
            self.poller = EventPoller(self.ctx.backend, self.ctx.cfg)
            self.poller.all_events.connect(self.events.on_today)
            self.poller.new_events.connect(self.on_new_events)
            self.poller.status.connect(self._poll_status)
            self.poller.start()
        else:
            self.poller.poke()
        self.cam_timer.start()
        self._prefetch_lan()
        if self.ctx.cfg.get("reopen_popouts", True):
            for serial in self.ctx.cfg.get("open_popouts", []):
                if serial in cams:
                    self.open_popout(serial)
            for serial in self.ctx.cfg.get("open_pips", []):
                if serial in cams and not (self.pip is not None and serial in self.pip.streams):
                    self.open_pip(serial)
            cur = self.ctx.cfg.get("pip_current")
            if self.pip is not None and cur in self.pip.streams:
                self.pip.show_camera(cur)
        if self.pages.currentIndex() == 3 and cams:
            self.go(0)

    def _prefetch_lan(self) -> None:
        """Fetch each camera's LAN details in the background now, so pressing play
        doesn't wait on EZVIZ."""
        if not self.ctx.cfg.get("ezviz_lan", True):
            return
        for cam in self.ctx.backend.cameras.values():
            if cam.serial.startswith("ring-"):
                continue
            if cam.online and not self.ctx.is_battery(cam) and self.ctx.cfg.cam(cam.serial).get("source", "auto") in ("auto", "lan"):
                run_async(lambda s=cam.serial: self.ctx.backend.lan_credentials(s), None, lambda _e: None)

    def after_sign_out(self) -> None:
        self.set_connection("idle", "Not connected", "Sign in under Settings")
        if self.poller:
            self.poller.stop()
            self.poller.wait(3000)
            self.poller = None
        for w in list(self.popouts.values()) + ([self.pip] if self.pip is not None else []):
            w.close()
        self.ctx.proxies.stop_all()
        self.cam_timer.stop()
        self.cameras_changed()

    def refresh_cameras(self) -> None:
        run_async(self.ctx.backend.load_cameras, lambda _c: self.cameras_changed())

    def cameras_changed(self) -> None:
        cams = self.ctx.backend.cameras
        self.live.set_cameras(cams)
        self.events.set_cameras(cams)
        self.clips.set_cameras(cams)
        self._build_tray_menu()

    def _poll_status(self, text: str) -> None:
        self.status.showMessage(text)
        if text.startswith("Couldn't"):
            self.set_connection("error", "Connection problem", "Retrying automatically")
        else:
            self._update_conn_card(text.replace("Events updated", "Checked for events"))

    def _update_conn_card(self, extra: str = "") -> None:
        cams = self.ctx.backend.cameras
        on = sum(1 for c in cams.values() if c.online)
        sub = f"{on} of {len(cams)} cameras online"
        if extra:
            sub += f"\n{extra}"
        self.set_connection("ok", "Connected to EZVIZ", sub)

    # ---- navigation -----------------------------------------------------------
    def go(self, index: int) -> None:
        prev = self.pages.currentIndex()
        self.pages.setCurrentIndex(index)
        self.nav_btns[index].setChecked(True)
        for i, b in enumerate(self.nav_btns):
            theme.set_icon(b, b._icon_name, "white" if i == index else theme.MUTED, 16)
        # cameras keep playing while you look at other pages
        if prev == 2 and index != 2:
            self.clips.release()
        if index == 1:
            self.events._lazy.start()

    def open_live(self, serial: str) -> None:
        self.bring_to_front()
        self.open_popout(serial)

    def open_event(self, ev: Event) -> None:
        self.bring_to_front()
        self.go(1)
        self.events.show_event(ev)

    def find_clip(self, serial: str, when, ev=None) -> None:
        if str(serial).startswith("ring-"):
            if ev is not None:
                from .config import temp_dir
                self.status.showMessage("Downloading the Ring recording…")
                self.ctx.ring.fetch_recording(ev, temp_dir())
            return
        self.go(2)
        self.clips.find(serial, when, ev)

    def bring_to_front(self) -> None:
        self.showNormal() if self.isMinimized() else self.show()
        self.raise_()
        self.activateWindow()

    # ---- pop-outs ----------------------------------------------------------------
    def _stop_other_views(self, serial: str, keep: str) -> None:
        """A camera plays in one place at a time: opening it in a window or the PiP
        stops it in the grid and wherever else it was open."""
        tile = self.live.tiles.get(serial)
        if tile is not None and tile.active:
            tile.stop()
        if keep != "window" and serial in self.popouts:
            self.popouts[serial].close()
        if self.pip is not None and not _alive(self.pip):
            self.pip = None
        if keep != "pip" and self.pip is not None and serial in self.pip.streams:
            self.pip.remove_camera(serial, f"opened in the {keep or 'grid'} instead")  # closes the PiP if it was the only camera

    def open_popout(self, serial: str) -> None:
        cam = self.ctx.backend.cameras.get(serial)
        if not cam:
            return
        self._stop_other_views(serial, keep="window")
        if serial in self.popouts:
            w = self.popouts[serial]
            w.showNormal()
            w.raise_()
            w.activateWindow()
            if not w.tile.active:
                w.tile.autostart()
            return
        w = CameraWindow(self.ctx, cam)
        w.closed.connect(self._popout_closed)
        w.pip_requested.connect(self.open_pip)
        self.popouts[serial] = w
        self._remember_popouts()
        w.show()

    def open_pip(self, serial: str) -> None:
        """Show a camera in the floating picture-in-picture window. Cameras already in
        it keep running; the drop-down on the PiP switches between them."""
        from .pip import PipWindow
        cam = self.ctx.backend.cameras.get(serial)
        if not cam:
            return
        self._stop_other_views(serial, keep="pip")
        if self.pip is not None and not _alive(self.pip):
            log("PiP window had gone; making a new one")
            self.pip = None
        if self.pip is None:
            self.pip = PipWindow(self.ctx)
            self.pip.closed.connect(self._pip_closed)
            self.pip.open_full.connect(self.open_popout)
            self.pip.streams_changed.connect(self._remember_pips)
        self.pip.add_camera(cam)
        self.pip.show()
        self.pip.raise_()

    def _pip_closed(self) -> None:
        self.pip = None
        if not self._quitting:
            self._remember_pips()

    def _remember_pips(self) -> None:
        if self._quitting and self.pip is None:
            return
        self.ctx.cfg.set("open_pips", list(self.pip.streams) if self.pip is not None else [])

    def _popout_closed(self, serial: str) -> None:
        self.popouts.pop(serial, None)
        if not self._quitting:
            self._remember_popouts()

    def _remember_popouts(self) -> None:
        self.ctx.cfg.set("open_popouts", list(self.popouts))

    # ---- events / notifications -----------------------------------------------------
    def on_new_events(self, events: list) -> None:
        self.notifier.handle(events)
        self.tray.setIcon(theme.app_icon(alert=True))
        QTimer.singleShot(60_000, lambda: self.tray.setIcon(theme.app_icon()))

    def toggle_snooze(self) -> None:
        n = self.ctx.cfg.data["notify"]
        n["snooze_until"] = 0 if time.time() < float(n.get("snooze_until", 0)) else time.time() + 3600
        self.ctx.cfg.save()
        self._update_snooze()

    def _update_snooze(self) -> None:
        until = float(self.ctx.cfg.get("notify").get("snooze_until", 0))
        if time.time() < until:
            self.snooze_btn.setText(f"  Snoozed until {time.strftime('%H:%M', time.localtime(until))}")
            self.snooze_btn.setToolTip("Click to turn alerts back on")
        else:
            self.snooze_btn.setText("  Snooze alerts 1 h")
            self.snooze_btn.setToolTip("Pause notifications for an hour")
        if hasattr(self, "act_snooze"):
            self.act_snooze.setText("Resume alerts" if time.time() < until else "Snooze alerts for 1 hour")

    def set_mode(self, mode: str, label: str) -> None:
        self.status.showMessage(f"Setting security mode to {label}…")

        def ok(_r):
            self.status.showMessage(f"Security mode: {label}")
            for k, b in self.mode_btns.items():
                b.setChecked(k == mode)

        def bad(e):
            self.status.showMessage(f"Couldn't change mode: {e}")
            for b in self.mode_btns.values():
                b.setChecked(False)

        run_async(lambda: self.ctx.backend.set_defence_mode(mode), ok, bad)

    # ---- tray ---------------------------------------------------------------------
    def _build_tray_menu(self) -> None:
        m = self.tray_menu
        m.clear()
        if getattr(self, "_update_rel", None) is not None:
            m.addAction(f"Install update {self._update_rel.version}…",
                        lambda: self._offer_update(self._update_rel, manual=True))
            m.addSeparator()
        m.addAction("Open HomeCam", self.bring_to_front)
        cams = self.ctx.backend.cameras
        if cams:
            sub = m.addMenu("View camera")
            for serial in self.live.ordered_serials():
                sub.addAction(self.ctx.display_name(serial), lambda s=serial: self.open_popout(s))
            pip = m.addMenu("Picture-in-picture")
            for serial in self.live.ordered_serials():
                pip.addAction(self.ctx.display_name(serial), lambda s=serial: self.open_pip(s))
        m.addSeparator()
        self.act_snooze = QAction("Snooze alerts for 1 hour", m)
        self.act_snooze.triggered.connect(self.toggle_snooze)
        m.addAction(self.act_snooze)
        modes = m.addMenu("Security mode")
        for label, mode in DEFENCE_MODES:
            modes.addAction(label, lambda mo=mode, la=label: self.set_mode(mo, la))
        m.addSeparator()
        m.addAction("Quit HomeCam", self.quit)
        self._update_snooze()

    def _tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible() and not self.isMinimized():
                self.hide()
                if self.ctx.cfg.get("pause_when_hidden", True):
                    self.live.pause()
            else:
                self.bring_to_front()
                self.live.resume()

    # ---- window behaviour ---------------------------------------------------------------
    def changeEvent(self, e) -> None:
        if getattr(self, "clips", None) is None:  # still being built
            return super().changeEvent(e)
        if e.type() == QEvent.WindowStateChange and self.ctx.cfg.get("pause_when_hidden", True):
            if self.isMinimized():
                self.live.pause()
                self.clips.pause()
            else:
                self.live.resume()
        super().changeEvent(e)

    def _save_geometry(self) -> None:
        if not self.isMinimized() and not self.isMaximized():
            g = self.geometry()
            self.ctx.cfg.data["window"] = [g.x(), g.y(), g.width(), g.height()]
            self.ctx.cfg.save()

    def closeEvent(self, e) -> None:
        self._save_geometry()
        if self.ctx.cfg.get("close_to_tray", True) and not self._quitting:
            e.ignore()
            self.hide()
            self.live.pause()
            self.clips.pause()
            if not self.ctx.cfg.get("tray_hint_shown"):
                self.tray.showMessage("HomeCam is still running",
                                      "It'll keep watching for events. Right-click the tray icon to quit.",
                                      theme.app_icon(), 5000)
                self.ctx.cfg.set("tray_hint_shown", True)
            return
        self.quit()

    # ---- updates ----------------------------------------------------------------------
    def _auto_update_check(self, at_start: bool = False) -> None:
        from . import updater
        if self.ctx.cfg.get("update_auto", True) and (at_start or updater.due(self.ctx.cfg)):
            self.check_for_updates(manual=False)

    def _confirm_update(self) -> None:
        """After an in-app update: say it worked, or offer to try again if it didn't."""
        from . import __version__, updater
        pend = self.ctx.cfg.get("update_pending")
        if not isinstance(pend, dict):
            return
        self.ctx.cfg.set("update_pending", None)
        to = str(pend.get("to") or "")
        updater.clean_updates()  # the downloaded installer isn't needed any more
        if not updater.is_newer(to, __version__):  # running the new version (or newer)
            log(f"update to {__version__} confirmed")
            self.tray.showMessage("HomeCam updated", f"You're now on HomeCam {__version__}.", theme.app_icon(), 6000)
            self.status.showMessage(f"Updated to HomeCam {__version__}")
            return
        log(f"update to {to} didn't finish (still {__version__})")
        box = QMessageBox(self)
        box.setWindowTitle("HomeCam update")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"The update to HomeCam {to} didn't finish — you're still on {__version__}.")
        box.setInformativeText("This can happen if HomeCam was busy. Try again now?")
        again = box.addButton("Try again", QMessageBox.AcceptRole)
        not_now = box.addButton("Not now", QMessageBox.RejectRole)
        box.setDefaultButton(not_now)
        box.setEscapeButton(not_now)
        box.exec()
        if box.clickedButton() is again:
            self.check_for_updates(manual=True)

    def check_for_updates(self, manual: bool = True) -> None:
        from . import __version__, updater
        if self._update_busy:
            return
        self._update_busy = True
        if manual:
            self.status.showMessage("Checking for updates…")

        def found(rel):
            self._update_busy = False
            updater.mark_checked(self.ctx.cfg)
            if not updater.is_newer(rel.version):
                if manual:
                    self.status.showMessage(f"HomeCam {__version__} is up to date.")
                    QMessageBox.information(self, "HomeCam", f"You're on the latest version ({__version__}).")
                return
            if not manual and self.ctx.cfg.get("update_skip") == rel.version:
                return
            self._update_rel = rel
            self._build_tray_menu()
            log(f"update available: {rel.version} (running {__version__})")
            from .gamefriendly import fullscreen_app
            if not manual and fullscreen_app():
                # never pop a question up over a game: a stray key could answer it
                log("update prompt held back: a full-screen app is in front")
                if getattr(self, "_update_wait", None) is not None:
                    self._update_wait.stop()
                self._update_wait = QTimer(self, interval=60_000)
                self._update_wait.timeout.connect(lambda r=rel: self._offer_when_free(r))
                self._update_wait.start()
            elif manual or self.isVisible():
                self._offer_update(rel, manual)
            else:
                self.tray.showMessage("HomeCam update available",
                                      f"Version {rel.version} is ready. Right-click the tray icon to install it.",
                                      theme.app_icon(), 8000)

        def failed(err):
            self._update_busy = False
            log(f"update check failed: {err}")
            if manual:
                self.status.showMessage("Couldn't check for updates")
                QMessageBox.warning(self, "HomeCam", f"Couldn't check for updates.\n\n{err}")

        run_async(updater.latest_release, found, failed)

    def _offer_when_free(self, rel) -> None:
        from .gamefriendly import fullscreen_app
        if fullscreen_app():
            return
        t = getattr(self, "_update_wait", None)
        if t is not None:
            t.stop()
        if self.isVisible():
            self._offer_update(rel)
        else:
            self.tray.showMessage("HomeCam update available",
                                  f"Version {rel.version} is ready. Right-click the tray icon to install it.",
                                  theme.app_icon(), 8000)

    def _offer_update(self, rel, manual: bool = False) -> None:
        from . import __version__, updater
        notes = rel.notes if len(rel.notes) < 1500 else rel.notes[:1500] + "…"
        box = QMessageBox(self)
        box.setWindowTitle("HomeCam update")
        box.setIcon(QMessageBox.Information)
        box.setText(f"<b>HomeCam {rel.version} is available</b> (you have {__version__}).")
        box.setInformativeText(("What's new:\n" + notes) if notes else "")
        if updater.can_install():
            go = box.addButton("Update now", QMessageBox.AcceptRole)
        else:
            go = box.addButton("Open download page", QMessageBox.AcceptRole)
        later = box.addButton("Later", QMessageBox.RejectRole)
        skip = None if manual else box.addButton("Skip this version", QMessageBox.DestructiveRole)
        if not manual:   # a stray Enter, Space or Esc means "Later", never "Update now"
            box.setDefaultButton(later)
            box.setEscapeButton(later)
        box.exec()
        if box.clickedButton() is go:
            if updater.can_install():
                self._install_update(rel)
            else:
                from PySide6.QtGui import QDesktopServices
                from PySide6.QtCore import QUrl
                QDesktopServices.openUrl(QUrl(rel.page))
        elif skip is not None and box.clickedButton() is skip:
            self.ctx.cfg.set("update_skip", rel.version)
            self._update_rel = None
            self._build_tray_menu()

    def _install_update(self, rel) -> None:
        from PySide6.QtWidgets import QProgressDialog
        from . import updater
        dlg = QProgressDialog(f"Downloading HomeCam {rel.version}…", "Cancel", 0, 1000, self)
        dlg.setWindowTitle("HomeCam update")
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setValue(0)
        prog = {"got": 0, "total": rel.size, "cancel": False}

        def progress(got, total):
            prog["got"], prog["total"] = got, total or prog["total"]
            if prog["cancel"]:
                raise updater.UpdateError("Cancelled")

        def tick():
            t = prog["total"] or 1
            dlg.setValue(min(999, int(prog["got"] * 1000 / t)))
            dlg.setLabelText(f"Downloading HomeCam {rel.version}… {prog['got'] / 1e6:.0f} of {t / 1e6:.0f} MB")

        timer = QTimer(self, interval=200, timeout=tick)
        timer.start()
        dlg.canceled.connect(lambda: prog.__setitem__("cancel", True))

        def done(path):
            timer.stop()
            dlg.setValue(1000)
            dlg.setLabelText("Closing HomeCam to install — it will reopen in a moment…")
            try:
                updater.launch_installer(path)
            except Exception as e:  # noqa: BLE001
                dlg.close()
                QMessageBox.warning(self, "HomeCam", f"Couldn't start the installer.\n\n{e}")
                return
            # remember what we're updating to, so the next start can confirm it worked
            from . import __version__
            self.ctx.cfg.set("update_pending", {"to": rel.version, "from": __version__})
            self.ctx.exit_now = True  # don't wait on background downloads: the installer is waiting
            QTimer.singleShot(200, self.quit)

        def failed(err):
            timer.stop()
            dlg.close()
            if "Cancelled" not in str(err):
                QMessageBox.warning(self, "HomeCam", f"The update didn't download.\n\n{err}")

        run_async(lambda: updater.download(rel, progress), done, failed)

    def quit(self) -> None:
        log("HomeCam closing (Quit)")
        self._quitting = True
        self._save_geometry()
        self._remember_popouts()
        self._remember_pips()
        for w in list(self.popouts.values()) + ([self.pip] if self.pip is not None else []):
            w.close()
        self.live.stop_all()
        if self.poller:
            self.poller.stop()
            self.poller.wait(3000)
        self.ctx.proxies.stop_all()
        self.clips.shutdown()
        self.ctx.ring.stop()
        self.tray.hide()
        QApplication.quit()


def _alive(obj) -> bool:
    """False once Qt has deleted the window behind this Python object."""
    try:
        import shiboken6
        return shiboken6.isValid(obj)
    except Exception:
        return True


def _log_uncaught(kind, value, tb) -> None:
    """Errors inside button handlers are otherwise silent: put them in the log."""
    import traceback
    try:
        log("UNCAUGHT ERROR:\n" + "".join(traceback.format_exception(kind, value, tb)).rstrip())
    except Exception:
        pass
    if sys.stderr is not None:  # the installed app has no console
        try:
            sys.__excepthook__(kind, value, tb)
        except Exception:
            pass


def main(argv: list[str]) -> int:
    sys.excepthook = _log_uncaught
    if "--diagnose" in argv:
        from .diagnose import run
        return run()
    if getattr(sys, "frozen", False):
        from .config import migrate_from_store_python
        try:
            migrate_from_store_python()
        except Exception:
            pass
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication(argv)
    app.setApplicationName("HomeCam")
    app.setQuitOnLastWindowClosed(False)
    theme.apply(app)
    app.setWindowIcon(theme.app_icon())
    if sys.platform.startswith("win"):
        try:  # own taskbar icon/grouping instead of python.exe's
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("HomeCam.EZVIZ")
        except Exception:
            pass

    # only one HomeCam at a time: a second launch just shows the first
    sock = QLocalSocket()
    sock.connectToServer("HomeCam-single-instance")
    if sock.waitForConnected(300):
        sock.write(b"show")
        sock.waitForBytesWritten(300)
        return 0
    QLocalServer.removeServer("HomeCam-single-instance")
    server = QLocalServer()
    server.listen("HomeCam-single-instance")

    cfg = Config()
    from .gamefriendly import set_priority
    set_priority(bool(cfg.get("game_friendly", True)), log)
    backend = EzvizBackend(cfg)
    ctx = Context(cfg, backend, CloudProxies(backend))
    from .openapi import OpenApi
    ctx.openapi = OpenApi(cfg)
    hidden = "--minimised" in argv or bool(cfg.get("start_minimised"))
    win = MainWindow(ctx, start_hidden=hidden)
    server.newConnection.connect(lambda: (server.nextPendingConnection(), win.bring_to_front()))
    app.aboutToQuit.connect(ctx.proxies.stop_all)
    rc = app.exec()
    if getattr(ctx, "exit_now", False):
        # updating: leave straight away (background jobs would hold the files the
        # installer needs to replace); settings were saved when HomeCam closed
        import os
        os._exit(0)
    del win
    return rc
