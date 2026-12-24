"""Settings page: account, cameras, notifications, app behaviour."""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTime, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QScrollArea, QSpinBox, QTabWidget,
                               QTimeEdit, QVBoxLayout, QWidget)

from .backend import NeedsSmsCode
from .config import EVENT_LABELS, EVENT_TYPES, camera_defaults, log
from .live import Context
from .workers import run_async

REGIONS = [
    ("Europe / UK", "apiieu.ezvizlife.com"),
    ("Americas", "apius.ezvizlife.com"),
    ("Asia / other", "apiisgp.ezvizlife.com"),
]


def _scroll(w: QWidget) -> QScrollArea:
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setFrameShape(QFrame.NoFrame)
    w.setObjectName("page")
    sa.setWidget(w)
    return sa


class SettingsView(QWidget):
    signed_in = Signal()
    signed_out = Signal()
    cameras_changed = Signal()
    test_notification = Signal()

    def __init__(self, ctx: Context):
        super().__init__()
        self.ctx = ctx
        self.setObjectName("page")
        title = QLabel("Settings")
        title.setObjectName("h1")
        sub = QLabel("Your account, cameras, notifications and how HomeCam behaves")
        sub.setObjectName("sub")
        self.tabs = QTabWidget()
        self.tabs.addTab(_scroll(self._account_tab()), "Account")
        self.tabs.addTab(self._cameras_tab(), "Cameras")
        self.tabs.addTab(_scroll(self._notify_tab()), "Notifications")
        self.tabs.addTab(_scroll(self._app_tab()), "App")
        if getattr(ctx, "ring", None) is not None:
            from .ring_ui import RingSettings
            self.tabs.insertTab(2, _scroll(RingSettings(ctx, ctx.chime)), "Ring doorbell")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 22, 28, 22)
        lay.setSpacing(2)
        lay.addWidget(title)
        lay.addWidget(sub)
        lay.addSpacing(10)
        lay.addWidget(self.tabs, 1)

    # ================================================================ account
    def _account_tab(self) -> QWidget:
        w = QWidget()
        self.acc_status = QLabel()
        self.acc_status.setWordWrap(True)
        self.email = QLineEdit(self.ctx.cfg.get("account", ""))
        self.email.setPlaceholderText("Your EZVIZ account email or phone")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("Only used to sign in — never saved")
        self.region = QComboBox()
        self.region.setEditable(True)
        for label, host in REGIONS:
            self.region.addItem(f"{label}  ({host})", host)
        cur = self.ctx.cfg.get("region", REGIONS[0][1])
        idx = self.region.findData(cur)
        if idx >= 0:
            self.region.setCurrentIndex(idx)
        else:
            self.region.setEditText(cur)
        self.btn_signin = QPushButton("Sign in")
        self.btn_signin.setObjectName("primary")
        self.btn_signin.clicked.connect(self._sign_in)
        self.btn_signout = QPushButton("Sign out")
        self.btn_signout.clicked.connect(self._sign_out)
        form = QFormLayout()
        form.addRow("Account", self.email)
        form.addRow("Password", self.password)
        form.addRow("Region", self.region)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_signin)
        btns.addWidget(self.btn_signout)
        btns.addStretch(1)
        note = QLabel("HomeCam talks to EZVIZ through the open-source pyezvizapi library (the one Home "
                      "Assistant uses). Only a session token is kept on this PC, in your AppData folder. "
                      "If EZVIZ sends you a verification code by SMS or email, you'll be asked for it.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        dev = QGroupBox("EZVIZ developer key — for older CloudPlay clips")
        dl = QFormLayout(dev)
        self.dev_key = QLineEdit(self.ctx.cfg.secret("open_app_key"))
        self.dev_key.setPlaceholderText("AppKey from ieuopen.ezviz.com → Console")
        self.dev_secret = QLineEdit()
        self.dev_secret.setEchoMode(QLineEdit.Password)
        self.dev_secret.setPlaceholderText("Saved" if self.ctx.cfg.secret("open_app_secret") else "AppSecret")
        self.dev_status = QLabel()
        self.dev_status.setObjectName("sub")
        self.dev_status.setWordWrap(True)
        dev_btn = QPushButton("Save and test")
        dev_btn.setObjectName("primary")
        dev_btn.clicked.connect(self._save_dev_key)
        dev_help = QLabel("EZVIZ's normal app connection only lists the newest 20 clips per camera. With your own "
                          "free developer key, HomeCam can play CloudPlay video from any time — e.g. straight from an "
                          "older event. Both values are stored in Windows Credential Manager.")
        dev_help.setWordWrap(True)
        dev_help.setObjectName("sub")
        dl.addRow(dev_help)
        dl.addRow("AppKey", self.dev_key)
        dl.addRow("AppSecret", self.dev_secret)
        dl.addRow(dev_btn, self.dev_status)
        lay = QVBoxLayout(w)
        lay.addWidget(self.acc_status)
        lay.addLayout(form)
        lay.addLayout(btns)
        lay.addSpacing(10)
        lay.addWidget(note)
        lay.addSpacing(10)
        lay.addWidget(dev)
        lay.addStretch(1)
        self.refresh_account()
        return w

    def _save_dev_key(self) -> None:
        key = self.dev_key.text().strip()
        secret = self.dev_secret.text().strip()
        if key:
            self.ctx.cfg.set_secret("open_app_key", key)
        if secret:
            self.ctx.cfg.set_secret("open_app_secret", secret)
        self.dev_secret.clear()
        self.dev_secret.setPlaceholderText("Saved" if self.ctx.cfg.secret("open_app_secret") else "AppSecret")
        self.dev_status.setText("Checking with EZVIZ…")
        api = getattr(self.ctx, "openapi", None)
        if api is None:
            return
        run_async(lambda: api.token(force=True),
                  lambda _r: self.dev_status.setText("✅ Developer key works. Older CloudPlay clips are now available."),
                  lambda e: self.dev_status.setText(f"❌ {e}"))

    def refresh_account(self) -> None:
        if self.ctx.backend.signed_in:
            n = len(self.ctx.backend.cameras)
            self.acc_status.setText(f"✅ Signed in — {n} camera{'s' if n != 1 else ''} found.")
        elif self.ctx.backend.has_token():
            self.acc_status.setText("Saved session found — connecting…")
        else:
            self.acc_status.setText("Not signed in.")
        self.btn_signout.setEnabled(self.ctx.backend.signed_in or self.ctx.backend.has_token())

    def _region_host(self) -> str:
        text = self.region.currentText().strip()
        idx = self.region.currentIndex()
        if idx >= 0 and text == self.region.itemText(idx):
            return self.region.itemData(idx)
        return text.split("(")[-1].rstrip(")").strip() if "(" in text else text

    def _sign_in(self, sms_code: str = "") -> None:
        email, pw, region = self.email.text().strip(), self.password.text(), self._region_host()
        if not sms_code and (not email or not pw):
            QMessageBox.information(self, "Sign in", "Enter your EZVIZ account and password.")
            return
        self.ctx.cfg.set("account", email)
        self.ctx.cfg.set("region", region)
        self.btn_signin.setEnabled(False)
        self.acc_status.setText("Signing in…")

        def work():
            try:
                self.ctx.backend.login(email, pw, region, sms_code=sms_code)
            except NeedsSmsCode as e:
                return ("needs_code", str(e))
            self.ctx.backend.load_cameras()
            return ("ok", "")

        run_async(work, self._signin_ok, self._signin_err)

    def _signin_ok(self, res) -> None:
        self.btn_signin.setEnabled(True)
        if res[0] == "needs_code":
            code, ok = QInputDialog.getText(self, "Verification code",
                                            f"{res[1]}\n\nEnter the code EZVIZ sent you:")
            if ok and code.strip():
                self._sign_in(sms_code=code.strip())
            else:
                self.acc_status.setText("Sign-in cancelled.")
            return
        self.password.clear()
        self.refresh_account()
        self.reload_cameras()
        self.signed_in.emit()

    def _signin_err(self, err: str) -> None:
        self.btn_signin.setEnabled(True)
        self.acc_status.setText(f"❌ {err}")

    def _sign_out(self) -> None:
        self.ctx.backend.forget_token()
        self.ctx.backend.cameras = {}
        self.refresh_account()
        self.reload_cameras()
        self.signed_out.emit()

    # ================================================================ cameras
    def _cameras_tab(self) -> QWidget:
        w = QWidget()
        w.setObjectName("page")
        self.cam_list = QListWidget()
        self.cam_list.setObjectName("plain")
        self.cam_list.setMaximumWidth(260)
        self.cam_list.setDragDropMode(QAbstractItemView.InternalMove)
        self.cam_list.model().rowsMoved.connect(self._order_changed)
        self.cam_list.currentItemChanged.connect(self._cam_selected)
        hint = QLabel("Drag to reorder the live grid.")
        hint.setObjectName("muted")
        left = QVBoxLayout()
        left.addWidget(self.cam_list, 1)
        left.addWidget(hint)

        self.f_nick = QLineEdit()
        self.f_nick.setPlaceholderText("Name shown in HomeCam (leave blank to use the EZVIZ name)")
        self.f_code = QLineEdit()
        self.f_code.setEchoMode(QLineEdit.Password)
        self.f_code.setPlaceholderText("6 capital letters on the camera's sticker")
        show = QCheckBox("Show")
        show.toggled.connect(lambda on: self.f_code.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        code_row = QHBoxLayout()
        code_row.addWidget(self.f_code, 1)
        code_row.addWidget(show)
        self.btn_getkey = QPushButton("Get it from EZVIZ…")
        self.btn_getkey.setToolTip("EZVIZ emails or texts you a security code; enter it and HomeCam saves the key")
        self.btn_getkey.clicked.connect(self._get_key)
        code_row.addWidget(self.btn_getkey)
        self.f_source = QComboBox()
        for label, key in (("Automatic (LAN when home, cloud when away)", "auto"),
                           ("LAN like the EZVIZ app (no setup needed)", "lan"),
                           ("Local network via RTSP (needs RTSP switched on)", "rtsp"),
                           ("Always EZVIZ cloud", "cloud")):
            self.f_source.addItem(label, key)
        self.f_battery = QComboBox()
        for label, key in (("Detect automatically", "auto"), ("Yes — wake only on click", "yes"), ("No", "no")):
            self.f_battery.addItem(label, key)
        self.f_stream = QComboBox()
        self.f_stream.addItem("Sub stream (light on CPU)", "sub")
        self.f_stream.addItem("Main stream (full quality)", "main")
        self.f_hidden = QCheckBox("Hide this camera everywhere (e.g. the holiday camera when it's packed away)")
        self.f_ip = QLineEdit()
        self.f_ip.setPlaceholderText("Leave blank to use the IP EZVIZ reports")
        self.f_template = QLineEdit()
        self.f_user = QLineEdit()
        self.cam_info = QLabel()
        self.cam_info.setObjectName("muted")
        self.cam_info.setWordWrap(True)
        code_help = QLabel("This code unlocks encrypted snapshots and clips on this PC. If you've changed the "
                           "camera's encryption password in the EZVIZ app, enter that instead. Don't know it? Press "
                           "'Get it from EZVIZ…' — EZVIZ emails you a security code, and once you enter it "
                           "HomeCam saves the key so you're never asked again.")
        code_help.setWordWrap(True)
        code_help.setObjectName("muted")
        save = QPushButton("Save camera settings")
        save.setObjectName("primary")
        save.clicked.connect(self._save_cam)
        rtsp_help = QLabel("At home, HomeCam connects straight to the camera over your Wi-Fi, the same way the "
                           "EZVIZ app's LAN option does — nothing to set up. Away from home it uses the cloud. "
                           "(If you've switched RTSP on for a camera, HomeCam uses that first.) Battery "
                           "cameras always use the cloud.")
        self.btn_lantest = QPushButton("Test LAN connection")
        self.btn_lantest.setToolTip("Check whether this camera works over your home network like in the EZVIZ app")
        self.btn_lantest.clicked.connect(self._test_lan)
        rtsp_help.setWordWrap(True)
        rtsp_help.setObjectName("muted")

        form = QFormLayout()
        form.addRow("Name", self.f_nick)
        form.addRow("Verification code", code_row)
        form.addRow("", code_help)
        src_row = QHBoxLayout()
        src_row.addWidget(self.f_source, 1)
        src_row.addWidget(self.btn_lantest)
        form.addRow("Live view via", src_row)
        form.addRow("Battery camera", self.f_battery)
        form.addRow("In the grid use", self.f_stream)
        form.addRow("", self.f_hidden)
        adv = QGroupBox("Advanced (local view)")
        af = QFormLayout(adv)
        af.addRow("Camera IP", self.f_ip)
        af.addRow("RTSP user", self.f_user)
        af.addRow("RTSP URL template", self.f_template)
        right = QVBoxLayout()
        right.addWidget(self.cam_info)
        right.addLayout(form)
        right.addWidget(adv)
        right.addWidget(rtsp_help)
        right.addWidget(save, 0, Qt.AlignLeft)
        right.addStretch(1)
        rw = QWidget()
        rw.setLayout(right)
        lay = QHBoxLayout(w)
        lay.addLayout(left)
        lay.addWidget(_scroll(rw), 1)
        return w

    def reload_cameras(self) -> None:
        cams = self.ctx.backend.cameras
        order = self.ctx.cfg.get("camera_order", [])
        serials = [s for s in order if s in cams] + sorted(s for s in cams if s not in order)
        cur = self.cam_list.currentItem().data(Qt.UserRole) if self.cam_list.currentItem() else None
        self.cam_list.blockSignals(True)
        self.cam_list.clear()
        for s in serials:
            it = QListWidgetItem(self.ctx.display_name(s) + ("  (hidden)" if self.ctx.cfg.cam(s).get("hidden") else ""))
            it.setData(Qt.UserRole, s)
            self.cam_list.addItem(it)
        self.cam_list.blockSignals(False)
        for i in range(self.cam_list.count()):
            if self.cam_list.item(i).data(Qt.UserRole) == cur:
                self.cam_list.setCurrentRow(i)
                break
        else:
            if self.cam_list.count():
                self.cam_list.setCurrentRow(0)
        self._rebuild_rules()
        self.refresh_account()

    def _order_changed(self, *_a) -> None:
        order = [self.cam_list.item(i).data(Qt.UserRole) for i in range(self.cam_list.count())]
        self.ctx.cfg.set("camera_order", order)
        self.cameras_changed.emit()

    def _cam_selected(self, item, _prev=None) -> None:
        if not item:
            return
        s = item.data(Qt.UserRole)
        c = self.ctx.cfg.cam(s)
        cam = self.ctx.backend.cameras.get(s)
        self.f_nick.setText(c.get("nickname", ""))
        self.f_code.setText(self.ctx.cfg.code(s))
        self.f_source.setCurrentIndex(max(0, self.f_source.findData(c.get("source", "auto"))))
        self.f_battery.setCurrentIndex(max(0, self.f_battery.findData(c.get("battery_mode", "auto"))))
        self.f_stream.setCurrentIndex(max(0, self.f_stream.findData(c.get("grid_stream", "sub"))))
        self.f_hidden.setChecked(bool(c.get("hidden")))
        self.f_ip.setText(c.get("rtsp_ip", ""))
        ezviz = not str(s).startswith("ring-")  # Ring doorbells: name, hide and order only
        for wdg in (self.f_code, self.btn_getkey, self.f_source, self.btn_lantest, self.f_battery,
                    self.f_stream, self.f_ip, self.f_template, self.f_user):
            wdg.setEnabled(ezviz)
        self.f_user.setText(c.get("rtsp_user", "admin"))
        self.f_template.setText(c.get("rtsp_template", camera_defaults()["rtsp_template"]))
        if cam:
            bits = [f"EZVIZ name: {cam.name}", f"Serial: {cam.serial}",
                    "Online" if cam.online else "Offline"]
            if cam.local_ip:
                bits.append(f"LAN IP: {cam.local_ip}")
            if cam.category:
                bits.append(f"Model: {cam.category}")
            if cam.battery is not None:
                bits.append(f"Battery: {cam.battery}%")
            self.cam_info.setText(" · ".join(bits))

    def _get_key(self) -> None:
        item = self.cam_list.currentItem()
        if not item:
            return
        from .live import unlock_camera
        s = item.data(Qt.UserRole)
        self.btn_getkey.setEnabled(False)

        def done(ok):
            self.btn_getkey.setEnabled(True)
            if ok:
                self.f_code.setText(self.ctx.cfg.code(s))
                QMessageBox.information(self, "Saved", "Camera key saved — you won't be asked again.")
                self.cameras_changed.emit()

        unlock_camera(self.ctx, self, s, done)

    def _test_lan(self) -> None:
        from .workers import run_async
        item = self.cam_list.currentItem()
        serial = item.data(Qt.UserRole) if item else None
        if not serial:
            return
        cam = self.ctx.backend.cameras.get(serial)
        if cam is None:
            return
        name = self.ctx.display_name(serial)
        self.btn_lantest.setEnabled(False)
        self.btn_lantest.setText("Testing… (up to a minute)")
        flag = cam.raw.get("encrypted")
        # the camera allows only a few viewers at once: pause it while testing
        self.ctx.proxies.force_release(serial)

        def done(report):
            self.btn_lantest.setEnabled(True)
            self.btn_lantest.setText("Test LAN connection")
            log(f"{serial}: LAN test\n{report}")
            box = QMessageBox(self)
            box.setWindowTitle(f"LAN test — {name}")
            box.setText(report)
            copy = box.addButton("Copy report", QMessageBox.ActionRole)
            box.addButton(QMessageBox.Ok)
            box.exec()
            if box.clickedButton() is copy:
                QApplication.clipboard().setText(f"HomeCam LAN test — {name}\n{report}")

        def failed(err):
            done(f"The test couldn't run: {err}")

        run_async(lambda: self.ctx.backend.lan_test(serial, flag if isinstance(flag, bool) else None),
                  done, failed)

    def _save_cam(self) -> None:
        item = self.cam_list.currentItem()
        if not item:
            return
        s = item.data(Qt.UserRole)
        self.ctx.cfg.set_cam(s, {
            "nickname": self.f_nick.text().strip(),
            "source": self.f_source.currentData(),
            "battery_mode": self.f_battery.currentData(),
            "grid_stream": self.f_stream.currentData(),
            "hidden": self.f_hidden.isChecked(),
            "rtsp_ip": self.f_ip.text().strip(),
            "rtsp_user": self.f_user.text().strip() or "admin",
            "rtsp_template": self.f_template.text().strip() or camera_defaults()["rtsp_template"],
        })
        self.ctx.cfg.set_code(s, self.f_code.text())
        self.reload_cameras()
        self.cameras_changed.emit()

    # ================================================================ notifications
    def _notify_tab(self) -> QWidget:
        w = QWidget()
        n = self.ctx.cfg.get("notify")
        self.n_enabled = QCheckBox("Show notifications")
        self.n_enabled.setChecked(n.get("enabled", True))
        self.n_style = QComboBox()
        for label, key in (("HomeCam pop-up with snapshot", "popup"), ("Windows notification", "windows"),
                           ("Both", "both")):
            self.n_style.addItem(label, key)
        self.n_style.setCurrentIndex(max(0, self.n_style.findData(n.get("style", "popup"))))
        self.n_secs = QSpinBox()
        self.n_secs.setRange(3, 120)
        self.n_secs.setSuffix(" s")
        self.n_secs.setValue(int(n.get("popup_seconds", 8)))
        self.n_corner = QComboBox()
        for c in ("bottom-right", "top-right", "bottom-left", "top-left"):
            self.n_corner.addItem(c.replace("-", " ").capitalize(), c)
        self.n_corner.setCurrentIndex(max(0, self.n_corner.findData(n.get("popup_corner", "bottom-right"))))
        self.n_sound = QCheckBox("Play a sound")
        self.n_sound.setChecked(n.get("sound", True))
        self.n_quiet = QCheckBox("Quiet hours")
        self.n_quiet.setChecked(n.get("quiet_enabled", False))
        self.n_qs = QTimeEdit(QTime.fromString(n.get("quiet_start", "23:00"), "HH:mm"))
        self.n_qe = QTimeEdit(QTime.fromString(n.get("quiet_end", "07:00"), "HH:mm"))
        for t in (self.n_qs, self.n_qe):
            t.setDisplayFormat("HH:mm")
        self.n_qdoor = QCheckBox("…but still tell me about the doorbell")
        self.n_qdoor.setChecked(n.get("quiet_allow_doorbell", True))
        qrow = QHBoxLayout()
        qrow.addWidget(self.n_quiet)
        qrow.addWidget(self.n_qs)
        qrow.addWidget(QLabel("to"))
        qrow.addWidget(self.n_qe)
        qrow.addStretch(1)
        g = QGroupBox("General")
        gf = QFormLayout(g)
        gf.addRow(self.n_enabled)
        gf.addRow("Style", self.n_style)
        gf.addRow("Pop-up stays for", self.n_secs)
        gf.addRow("Pop-up position", self.n_corner)
        gf.addRow(self.n_sound)
        gf.addRow(qrow)
        gf.addRow(self.n_qdoor)

        self.rules_box = QGroupBox("Per camera — what to notify about")
        self.rules_lay = QVBoxLayout(self.rules_box)
        self.rule_widgets = {}

        save = QPushButton("Save notification settings")
        save.setObjectName("primary")
        save.clicked.connect(self._save_notify)
        test = QPushButton("Send a test notification")
        test.clicked.connect(lambda: (self._save_notify(), self.test_notification.emit()))
        btns = QHBoxLayout()
        btns.addWidget(save)
        btns.addWidget(test)
        btns.addStretch(1)
        lay = QVBoxLayout(w)
        lay.addWidget(g)
        lay.addWidget(self.rules_box)
        lay.addLayout(btns)
        lay.addStretch(1)
        return w

    def _rebuild_rules(self) -> None:
        while self.rules_lay.count():
            it = self.rules_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.rule_widgets = {}
        cams = self.ctx.backend.cameras
        if not cams:
            self.rules_lay.addWidget(QLabel("Sign in to see your cameras."))
            return
        for s in cams:
            r = self.ctx.cfg.rule(s)
            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 2, 0, 2)
            on = QCheckBox(self.ctx.display_name(s))
            on.setChecked(r.get("enabled", True))
            on.setMinimumWidth(170)
            rl.addWidget(on)
            types = {}
            for t in EVENT_TYPES:
                cb = QCheckBox(EVENT_LABELS[t])
                cb.setChecked(t in r.get("types", []))
                types[t] = cb
                rl.addWidget(cb)
            cd = QSpinBox()
            cd.setRange(0, 3600)
            cd.setSuffix(" s gap")
            cd.setToolTip("Minimum time between notifications of the same type from this camera")
            cd.setValue(int(r.get("cooldown_s", 60)))
            rl.addWidget(cd)
            rl.addStretch(1)
            self.rules_lay.addWidget(row)
            self.rule_widgets[s] = (on, types, cd)

    def _save_notify(self) -> None:
        n = self.ctx.cfg.data["notify"]
        n.update({
            "enabled": self.n_enabled.isChecked(),
            "style": self.n_style.currentData(),
            "popup_seconds": self.n_secs.value(),
            "popup_corner": self.n_corner.currentData(),
            "sound": self.n_sound.isChecked(),
            "quiet_enabled": self.n_quiet.isChecked(),
            "quiet_start": self.n_qs.time().toString("HH:mm"),
            "quiet_end": self.n_qe.time().toString("HH:mm"),
            "quiet_allow_doorbell": self.n_qdoor.isChecked(),
        })
        for s, (on, types, cd) in self.rule_widgets.items():
            n.setdefault("rules", {})[s] = {
                "enabled": on.isChecked(),
                "types": [t for t, cb in types.items() if cb.isChecked()],
                "cooldown_s": cd.value(),
            }
        self.ctx.cfg.save()

    # ================================================================ app
    def _app_tab(self) -> QWidget:
        w = QWidget()
        c = self.ctx.cfg
        self.a_poll = QSpinBox()
        self.a_poll.setRange(10, 600)
        self.a_poll.setSuffix(" s")
        self.a_poll.setValue(int(c.get("poll_interval_s", 30)))
        self.a_push = QCheckBox("Instant push from EZVIZ (experimental — may ask for a verification code)")
        self.a_push.setChecked(bool(c.get("instant_push")))
        self.a_pause = QCheckBox("Pause live cameras while HomeCam is minimised or in the tray (saves CPU and data)")
        self.a_pause.setChecked(bool(c.get("pause_when_hidden", True)))
        self.a_tray = QCheckBox("Closing the window keeps HomeCam running in the tray (for notifications)")
        self.a_tray.setChecked(bool(c.get("close_to_tray", True)))
        self.a_min = QCheckBox("Start minimised to the tray")
        self.a_min.setChecked(bool(c.get("start_minimised")))
        self.a_boot = QCheckBox("Start HomeCam when I sign in to Windows")
        self.a_boot.setChecked(_autostart_enabled())
        self.a_boot.setEnabled(sys.platform.startswith("win"))
        self.a_bat = QSpinBox()
        self.a_bat.setRange(1, 30)
        self.a_bat.setSuffix(" min")
        self.a_bat.setValue(int(c.get("battery_view_minutes", 2)))
        self.a_lat = QCheckBox("Low-latency live view (turn off if a camera stutters or won't start)")
        self.a_lat.setChecked(bool(c.get("low_latency", True)))
        self.a_auto = QCheckBox("Start all cameras automatically when I open the Live page")
        self.a_auto.setChecked(bool(c.get("live_autostart", False)))
        self.a_pop = QCheckBox("Reopen pop-out camera windows where I left them")
        self.a_pop.setChecked(bool(c.get("reopen_popouts", True)))
        save = QPushButton("Save")
        save.setObjectName("primary")
        save.clicked.connect(self._save_app)
        from . import __version__
        self.a_lan = QCheckBox("At home, connect to cameras over Wi-Fi like the EZVIZ app (LAN view)")
        self.a_lan.setChecked(bool(c.get("ezviz_lan", True)))
        self.a_upd = QCheckBox("Check for updates automatically (at start and every few hours)")
        self.a_upd.setChecked(bool(c.get("update_auto", True)))
        self.a_game = QCheckBox("Game-friendly: let games and other apps go first, and ease off the "
                                "picture-in-picture while a full-screen game is in front")
        self.a_game.setChecked(bool(c.get("game_friendly", True)))
        upd_btn = QPushButton("Check for updates")
        upd_btn.clicked.connect(lambda: getattr(self.ctx, "check_updates", lambda manual=True: None)(True))
        ver_row = QWidget()
        vl = QHBoxLayout(ver_row)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.addWidget(QLabel(f"HomeCam {__version__}"))
        vl.addWidget(upd_btn)
        vl.addStretch(1)
        self.mem_lbl = QLabel()
        self.mem_lbl.setObjectName("sub")
        from PySide6.QtCore import QTimer
        self._mem_timer = QTimer(self, interval=4000, timeout=self._update_mem)
        self._mem_timer.start()
        self._update_mem()
        f = QFormLayout(w)
        f.addRow(self.a_lan)
        f.addRow("Version", ver_row)
        f.addRow(self.a_upd)
        f.addRow(self.a_game)
        f.addRow("Memory in use", self.mem_lbl)
        f.addRow("Check for new events every", self.a_poll)
        f.addRow(self.a_push)
        f.addRow("Battery camera live view stops after", self.a_bat)
        f.addRow(self.a_lat)
        f.addRow(self.a_auto)
        f.addRow(self.a_pause)
        f.addRow(self.a_pop)
        f.addRow(self.a_tray)
        f.addRow(self.a_min)
        f.addRow(self.a_boot)
        f.addRow(save)
        return w

    def _update_mem(self) -> None:
        mb = process_memory_mb()
        if mb is None:
            self.mem_lbl.setText("Not available on this system")
            return
        self.mem_lbl.setText(f"{mb:.0f} MB  ·  each camera that's playing adds roughly 30–90 MB "
                             f"(more for full-quality streams)")

    def _save_app(self) -> None:
        c = self.ctx.cfg
        c.data.update({
            "poll_interval_s": self.a_poll.value(),
            "instant_push": self.a_push.isChecked(),
            "pause_when_hidden": self.a_pause.isChecked(),
            "close_to_tray": self.a_tray.isChecked(),
            "start_minimised": self.a_min.isChecked(),
            "battery_view_minutes": self.a_bat.value(),
            "reopen_popouts": self.a_pop.isChecked(),
            "live_autostart": self.a_auto.isChecked(),
            "low_latency": self.a_lat.isChecked(),
            "update_auto": self.a_upd.isChecked(),
            "game_friendly": self.a_game.isChecked(),
            "ezviz_lan": self.a_lan.isChecked(),
        })
        c.save()
        _set_autostart(self.a_boot.isChecked())
        from .gamefriendly import set_priority
        set_priority(self.a_game.isChecked(), log)


# ---------------------------------------------------------------- memory
def process_memory_mb() -> float | None:
    """HomeCam's own memory use as Task Manager's 'Memory' column shows it
    (private working set) where available."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                        ("PrivateUsage", ctypes.c_size_t)]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024 * 1024)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- autostart
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimised'
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    launcher = Path(__file__).resolve().parent.parent / "HomeCam.pyw"
    return f'"{pyw if pyw.exists() else exe}" "{launcher}" --minimised'


def _autostart_enabled() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.QueryValueEx(k, "HomeCam")
            return True
    except Exception:
        return False


def _set_autostart(on: bool) -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, "HomeCam", 0, winreg.REG_SZ, _launch_command())
            else:
                try:
                    winreg.DeleteValue(k, "HomeCam")
                except FileNotFoundError:
                    pass
    except Exception:
        pass
