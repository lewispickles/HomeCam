"""Settings storage for HomeCam.

Everything lives in %APPDATA%\\HomeCam (or ~/.homecam elsewhere):
  config.json   - app settings, per-camera options, notification rules
  token.json    - the EZVIZ session token (your password is never stored)
Camera verification codes go into Windows Credential Manager via `keyring`
when it is installed, otherwise into config.json.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
from pathlib import Path

APP_NAME = "HomeCam"
KEYRING_SERVICE = "HomeCam-EZVIZ"

try:  # optional, but installed by requirements.txt
    import keyring  # type: ignore
except Exception:  # pragma: no cover
    keyring = None


# Installed build (PyInstaller): the program folder is read-only, so working
# files go to the user's own folders instead of next to the app.
FROZEN = bool(getattr(sys, "frozen", False))


def _local_dir(name: str) -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    d = base / APP_NAME / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def data_dir() -> Path:
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        d = base / APP_NAME
    else:
        d = Path.home() / ".homecam"
    d.mkdir(parents=True, exist_ok=True)
    return d


def temp_dir() -> Path:
    """Temporary files other programs (FFmpeg) must also see. Kept in the HomeCam
    folder: the Microsoft Store build of Python redirects AppData privately."""
    if FROZEN:
        return _local_dir("temp")
    d = Path(__file__).resolve().parent.parent / "temp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Path:
    """Logs live next to the app (HomeCam\\logs) so they're easy to find and share."""
    if FROZEN:
        return _local_dir("logs")
    d = Path(__file__).resolve().parent.parent / "logs"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        return data_dir()


def log(msg: str) -> None:
    import datetime as _dt
    try:
        with open(logs_dir() / "homecam.log", "a", encoding="utf-8") as f:
            f.write(f"[{_dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def token_path() -> Path:
    return data_dir() / "token.json"


def cache_dir() -> Path:
    d = data_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clips_dir() -> Path:
    """Saved CloudPlay clips live in HomeCam\\clips. (The Microsoft Store build of
    Python redirects AppData behind the scenes, so Explorer couldn't find them.)"""
    if FROZEN:  # Videos\HomeCam
        d = Path.home() / "Videos" / APP_NAME
        d.mkdir(parents=True, exist_ok=True)
        return d
    d = Path(__file__).resolve().parent.parent / "clips"
    d.mkdir(parents=True, exist_ok=True)
    return d


def migrate_from_store_python() -> None:
    r"""The run.bat version used Microsoft Store Python, which secretly kept its
    settings under AppData\Local\Packages\PythonSoftwareFoundation...\LocalCache.
    The installed program sees the real AppData, so bring them across once.
    (Camera codes and keys are in Windows Credential Manager: nothing to move.)"""
    if not sys.platform.startswith("win"):
        return
    dst = data_dir()
    if (dst / "config.json").exists():
        return
    pkgs = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Packages"
    try:
        found = sorted(pkgs.glob("PythonSoftwareFoundation.Python.*/LocalCache/Roaming/" + APP_NAME),
                       key=lambda p: (p / "config.json").stat().st_mtime if (p / "config.json").exists() else 0,
                       reverse=True)
    except OSError:
        return
    import shutil
    for src in found:
        if (src / "config.json").exists():
            for name in ("config.json", "token.json"):
                try:
                    if (src / name).exists():
                        shutil.copy2(src / name, dst / name)
                except OSError:
                    pass
            log(f"brought settings across from {src}")
            return


EVENT_TYPES = ["person", "vehicle", "motion", "sound", "doorbell", "other"]
EVENT_LABELS = {
    "person": "Person",
    "vehicle": "Vehicle",
    "motion": "Motion",
    "sound": "Sound",
    "doorbell": "Doorbell",
    "other": "Other",
}

DEFAULT_RULE = {
    "enabled": True,
    "types": ["person", "vehicle", "motion", "sound", "doorbell", "other"],
    "cooldown_s": 60,
}

DEFAULTS = {
    "account": "",
    "region": "apiieu.ezvizlife.com",
    "poll_interval_s": 30,
    "instant_push": False,
    "grid": "auto",              # auto | 1 | 2 | 3 | 4  (columns)
    "pause_when_hidden": True,
    "live_autostart": False,
    "low_latency": True,
    "timezone": "Europe/London",
    "close_to_tray": True,
    "start_minimised": False,
    "battery_view_minutes": 2,
    "reopen_popouts": True,
    "camera_order": [],
    "cameras": {},               # serial -> per-camera settings (see camera_defaults)
    "popouts": {},               # serial -> [x, y, w, h] of open pop-out windows
    "notify": {
        "enabled": True,
        "style": "popup",        # popup | windows | both
        "popup_seconds": 8,
        "popup_corner": "bottom-right",
        "sound": True,
        "quiet_enabled": False,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
        "quiet_allow_doorbell": True,
        "snooze_until": 0,
        "rules": {},             # serial -> DEFAULT_RULE-like dict
    },
    "window": None,
}


def camera_defaults() -> dict:
    return {
        "nickname": "",
        "hidden": False,
        "source": "auto",        # auto | rtsp | cloud
        "rtsp_user": "admin",
        "rtsp_template": "rtsp://{user}:{code}@{ip}:{port}/h264/ch1/{stream}/av_stream",
        "rtsp_ip": "",           # override the IP reported by the cloud
        "grid_stream": "sub",    # sub | main
        "channel": 1,
    }


class Config:
    def __init__(self) -> None:
        self.path = data_dir() / "config.json"
        self._lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                self._merge(self.data, loaded)
            except Exception:
                pass

    @staticmethod
    def _merge(base: dict, new: dict) -> None:
        for k, v in new.items():
            if isinstance(v, dict) and isinstance(base.get(k), dict) and k not in ("cameras", "rules", "popouts"):
                Config._merge(base[k], v)
            else:
                base[k] = v

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    # ---- generic access -------------------------------------------------
    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        self.data[key] = value
        self.save()

    # ---- cameras --------------------------------------------------------
    def cam(self, serial: str) -> dict:
        cams = self.data.setdefault("cameras", {})
        c = camera_defaults()
        c.update(cams.get(serial, {}))
        return c

    def set_cam(self, serial: str, values: dict) -> None:
        cams = self.data.setdefault("cameras", {})
        cur = cams.get(serial, {})
        cur.update(values)
        cams[serial] = cur
        self.save()

    def rule(self, serial: str) -> dict:
        rules = self.data["notify"].setdefault("rules", {})
        r = copy.deepcopy(DEFAULT_RULE)
        r.update(rules.get(serial, {}))
        return r

    def set_rule(self, serial: str, rule: dict) -> None:
        self.data["notify"].setdefault("rules", {})[serial] = rule
        self.save()

    # ---- generic secrets (developer key etc.) -----------------------------
    def secret(self, name: str) -> str:
        return self.code(f"__{name}")

    def set_secret(self, name: str, value: str) -> None:
        self.set_code(f"__{name}", value)

    # ---- secrets (camera verification codes) ----------------------------
    def code(self, serial: str) -> str:
        if keyring is not None:
            try:
                v = keyring.get_password(KEYRING_SERVICE, serial)
                if v:
                    return v
            except Exception:
                pass
        return self.data.setdefault("codes", {}).get(serial, "")

    def set_code(self, serial: str, code: str) -> None:
        code = (code or "").strip()
        if keyring is not None:
            try:
                if code:
                    keyring.set_password(KEYRING_SERVICE, serial, code)
                else:
                    try:
                        keyring.delete_password(KEYRING_SERVICE, serial)
                    except Exception:
                        pass
                self.data.setdefault("codes", {}).pop(serial, None)
                self.save()
                return
            except Exception:
                pass
        self.data.setdefault("codes", {})[serial] = code
        self.save()
