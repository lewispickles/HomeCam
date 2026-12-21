"""Ring: the recording player window and the Settings → Ring page."""
from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QMessageBox, QPushButton, QSlider, QVBoxLayout, QWidget)

from . import theme
from .config import clips_dir, log


class RingClipWindow(QWidget):
    """Plays one Ring recording (downloaded to the temp folder); Save keeps it."""

    def __init__(self, ctx, ev, path: str):
        super().__init__(None, Qt.Window)
        self.ctx, self.ev, self.path = ctx, ev, Path(path)
        self.setAttribute(Qt.WA_DeleteOnClose)
        name = ctx.display_name(ev.serial)
        self.setWindowTitle(f"{name} — {ev.title} at {ev.when:%H:%M:%S}")
        self.resize(900, 560)
        self.video = QVideoWidget()
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.btn_play = theme.text_button("pause", "Pause", "Play / pause", height=34)
        self.btn_play.clicked.connect(self._toggle)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.sliderMoved.connect(self.player.setPosition)
        self.time_lbl = QLabel("0:00")
        self.time_lbl.setObjectName("muted")
        self.btn_save = theme.text_button("save", "Save", "Keep this recording", height=34)
        self.btn_save.clicked.connect(self._save)
        self.player.durationChanged.connect(lambda d: self.slider.setRange(0, d))
        self.player.positionChanged.connect(self._pos)
        self.player.playbackStateChanged.connect(self._state)
        bar = QHBoxLayout()
        bar.addWidget(self.btn_play)
        bar.addWidget(self.slider, 1)
        bar.addWidget(self.time_lbl)
        bar.addWidget(self.btn_save)
        lay = QVBoxLayout(self)
        lay.addWidget(self.video, 1)
        lay.addLayout(bar)
        theme.dark_titlebar(self)
        self.player.setSource(QUrl.fromLocalFile(str(self.path)))
        self.player.play()

    def _toggle(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _state(self, st) -> None:
        playing = st == QMediaPlayer.PlaybackState.PlayingState
        theme.set_button(self.btn_play, "pause" if playing else "play", "Pause" if playing else "Play")

    def _pos(self, ms: int) -> None:
        if not self.slider.isSliderDown():
            self.slider.setValue(ms)
        self.time_lbl.setText(f"{ms // 60000}:{ms // 1000 % 60:02d}")

    def _save(self) -> None:
        name = f"{self.ctx.display_name(self.ev.serial)}_{self.ev.when:%Y%m%d_%H%M%S}.mp4".replace(" ", "_")
        dst, _ = QFileDialog.getSaveFileName(self, "Save recording", str(clips_dir() / name), "Video (*.mp4)")
        if dst:
            shutil.copyfile(self.path, dst)
            self.btn_save.setText("Saved")

    def closeEvent(self, e) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        try:
            self.path.unlink(missing_ok=True)  # only kept if saved
        except OSError:
            pass
        super().closeEvent(e)


class RingSettings(QWidget):
    """Settings → Ring: sign in, devices, the ding-dong."""

    def __init__(self, ctx, chime):
        super().__init__()
        self.ctx, self.chime = ctx, chime
        ring = ctx.ring
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.email = QLineEdit(ctx.cfg.get("ring_email", ""))
        self.email.setPlaceholderText("Your Ring account email")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("Ring password (not saved)")
        self.btn_in = QPushButton("Sign in to Ring")
        self.btn_in.setObjectName("primary")
        self.btn_in.clicked.connect(self._sign_in)
        self.btn_out = QPushButton("Sign out")
        self.btn_out.clicked.connect(self._sign_out)
        self.devices = QLabel()
        self.devices.setObjectName("muted")
        self.devices.setWordWrap(True)
        self.chime_on = QCheckBox("Play a ding-dong on this PC when someone presses the doorbell")
        self.chime_on.setChecked(bool(ctx.cfg.get("ring_chime", True)))
        self.chime_on.toggled.connect(lambda v: ctx.cfg.set("ring_chime", v))
        self.alert_live = QCheckBox("Show the doorbell live in the alert when someone presses it")
        self.alert_live.setChecked(bool(ctx.cfg.get("ring_alert_live", True)))
        self.alert_live.toggled.connect(lambda v: ctx.cfg.set("ring_alert_live", v))
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(int(ctx.cfg.get("ring_chime_volume", 80)))
        self.volume.valueChanged.connect(lambda v: ctx.cfg.set("ring_chime_volume", v))
        test = theme.text_button("volume", "Play it", "Hear the ding-dong", height=30)
        test.clicked.connect(lambda: self.chime.play(force=True))
        vol_row = QHBoxLayout()
        vol_row.addWidget(self.volume, 1)
        vol_row.addWidget(test)
        note = QLabel("HomeCam uses the open-source library that Home Assistant uses for Ring (Ring has no "
                      "public app API). Your password is only sent to Ring to sign in; HomeCam keeps Ring's "
                      "sign-in token, not the password. Doorbell presses and motion appear in Events and pop "
                      "up as alerts, using your notification rules. Recordings need Ring Protect.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        form = QFormLayout()
        form.addRow("Status", self.status)
        form.addRow("Email", self.email)
        form.addRow("Password", self.password)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_in)
        btns.addWidget(self.btn_out)
        btns.addStretch(1)
        form.addRow("", btns)
        form.addRow("Devices", self.devices)
        self.alerts = QLabel()
        self.alerts.setObjectName("muted")
        form.addRow("Alerts", self.alerts)
        from PySide6.QtCore import QTimer
        self._status_timer = QTimer(self, interval=2000, timeout=lambda: self.alerts.setText(self.ctx.ring.alert_status()))
        self._status_timer.start()
        form.addRow("", self.chime_on)
        form.addRow("", self.alert_live)
        form.addRow("Chime volume", vol_row)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(note)
        lay.addStretch(1)
        ring.state.connect(self._state)
        ring.devices_changed.connect(self._devices)
        self._state("signed_in" if ring.signed_in else ("busy" if ring.has_token else "signed_out"),
                    "Connected" if ring.signed_in else ("Connecting…" if ring.has_token else "Not signed in"))
        self._devices()

    def _state(self, kind: str, msg: str) -> None:
        colour = {"signed_in": theme.OK, "error": theme.DANGER, "needs_code": theme.WARN}.get(kind, theme.MUTED)
        self.status.setText(f"<span style='color:{colour}'>●</span> {msg}")
        signed = kind == "signed_in"
        self.btn_out.setVisible(signed or self.ctx.ring.has_token)
        self.btn_in.setEnabled(kind != "busy")
        if kind == "needs_code":
            code, ok = QInputDialog.getText(self, "Ring verification",
                                            "Ring sent you a verification code (text, email or app).\nEnter it here:")
            if ok and code.strip():
                self.ctx.ring.sign_in(self.email.text().strip(), self.password.text(), code.strip())
            else:
                self._state("signed_out", "Sign-in cancelled")
        elif signed:
            self.password.clear()

    def _devices(self) -> None:
        devs = self.ctx.ring.devices
        self.devices.setText("\n".join(f"{d['name']} — {d['model']}" + ("" if d.get("subscribed") else
                                                                         " (no Ring Protect: no recordings)")
                                       for d in devs.values()) or "—")

    def _sign_in(self) -> None:
        email, pw = self.email.text().strip(), self.password.text()
        if not email or not pw:
            QMessageBox.information(self, "Ring", "Enter your Ring email and password.")
            return
        self.ctx.cfg.set("ring_email", email)
        log("Ring: signing in")
        self.ctx.ring.sign_in(email, pw)

    def _sign_out(self) -> None:
        if QMessageBox.question(self, "Ring", "Sign out of Ring on this PC?") == QMessageBox.Yes:
            self.ctx.ring.sign_out()
