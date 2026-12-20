"""Talks to the EZVIZ cloud through the open-source `pyezvizapi` library
(the same one Home Assistant uses).

The library is unofficial and changes often, so every call here is written
defensively: it tries the documented names first, falls back to older ones,
and turns failures into readable errors instead of crashes.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config import Config, log, token_path

CREATE_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0

# Request feeds for the unified message list. Each event is labelled with the
# most specific feed it appears in.
CATEGORY_FEEDS = [
    ("doorbell", 2701),
    ("person", 2403),
    ("vehicle", 2404),
    ("sound", 2405),
    ("motion", 2402),
    ("other", 92),       # the broad feed: anything not seen above
]
CATEGORY_PRIORITY = {name: i for i, (name, _) in enumerate(CATEGORY_FEEDS)}


class NeedsSmsCode(Exception):
    """EZVIZ wants a two-factor code (sent by SMS or email)."""


class BackendError(Exception):
    pass


@dataclasses.dataclass
class Camera:
    serial: str
    name: str
    online: bool
    local_ip: str = ""
    rtsp_port: int = 554
    battery: int | None = None
    category: str = ""
    raw: dict = dataclasses.field(default_factory=dict, repr=False)

    @property
    def is_battery(self) -> bool:
        if self.battery is not None:
            return True
        cat = (self.category or "").upper()
        return "BATTERY" in cat or cat.startswith("BC") or "CB" in cat[:3]


@dataclasses.dataclass
class Event:
    msg_id: str
    serial: str
    channel: int
    time_ms: int
    category: str
    title: str
    detail: str
    pic: str
    crypt: Any = None
    raw: dict = dataclasses.field(default_factory=dict, repr=False)

    @property
    def when(self) -> dt.datetime:
        return dt.datetime.fromtimestamp(self.time_ms / 1000)

    @property
    def key(self) -> str:
        return f"{self.serial}:{self.msg_id}"


@dataclasses.dataclass
class CloudClip:
    serial: str
    seq_id: str
    start: dt.datetime | None
    end: dt.datetime | None
    size: int
    cover: str
    raw: dict = dataclasses.field(default_factory=dict, repr=False)

    @property
    def key(self) -> str:
        """Several clips can share one seqId (it's a storage block), so the
        start time is part of what makes a clip unique."""
        return f"{self.seq_id}@{self.raw.get('startTime') or (self.start and self.start.isoformat())}"

    @property
    def duration_s(self) -> int:
        if self.start and self.end:
            return max(0, int((self.end - self.start).total_seconds()))
        return 0


# --------------------------------------------------------------------------
def _to_int(v, default=0) -> int:
    try:
        return int(float(v))
    except Exception:
        return default


def _parse_time(v) -> dt.datetime | None:
    """Accepts epoch seconds/ms, ISO strings and 'YYYY-MM-DD HH:MM:SS'."""
    if v in (None, "", 0):
        return None
    if isinstance(v, str) and v.isdigit() and len(v) == 14 and v[:2] in ("19", "20"):
        try:
            return dt.datetime.strptime(v, "%Y%m%d%H%M%S")
        except ValueError:
            pass
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        n = float(v)
        if n > 1e12:
            n /= 1000
        return dt.datetime.fromtimestamp(n)
    s = str(v).strip().replace("T", " ").rstrip("Z")
    for cand, fmt in ((s, "%Y-%m-%d %H:%M:%S.%f"), (s[:19], "%Y-%m-%d %H:%M:%S"),
                      (s[:14], "%Y%m%d%H%M%S"), (s[:15], "%Y%m%d %H%M%S")):
        try:
            return dt.datetime.strptime(cand, fmt)
        except Exception:
            continue
    try:
        return dt.datetime.fromisoformat(str(v))
    except Exception:
        return None


def _find_list(obj, keys=("message", "messages", "data", "videos", "records", "list", "items", "files")):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in keys:
            if isinstance(obj.get(k), list):
                return obj[k]
        for v in obj.values():
            if isinstance(v, (dict, list)):
                found = _find_list(v, keys)
                if found:
                    return found
    return []


def is_image(data: bytes | None) -> bool:
    return bool(data) and (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n")


def port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------
class EzvizBackend:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.client = None
        self._lock = threading.RLock()
        self.cameras: dict[str, Camera] = {}
        self.extra_cameras: dict[str, Camera] = {}  # Ring doorbells (added by the Ring service)
        self._push = None

    # ---- token ------------------------------------------------------------
    def _save_token(self, token=None) -> None:
        if token is None and self.client is not None:
            token = self.client.export_token()
        if not token:
            return
        path = token_path()
        try:
            from pyezvizapi.cloud.token_store import save_private_token  # type: ignore
            save_private_token(path, token)
            return
        except Exception:
            pass
        if dataclasses.is_dataclass(token):
            token = dataclasses.asdict(token)
        path.write_text(json.dumps(token, default=str, indent=2), encoding="utf-8")

    def _load_token(self):
        path = token_path()
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def has_token(self) -> bool:
        return self._load_token() is not None

    def forget_token(self) -> None:
        try:
            token_path().unlink()
        except FileNotFoundError:
            pass
        self.client = None

    # ---- login ------------------------------------------------------------
    def login(self, account: str = "", password: str = "", region: str = "", sms_code: str = "") -> None:
        """Log in. Raises NeedsSmsCode when EZVIZ asks for a 2FA code; call
        again with sms_code= (the same client is reused)."""
        try:
            from pyezvizapi import EzvizClient  # type: ignore
        except ImportError as e:
            raise BackendError("pyezvizapi is not installed. Run install.bat first.") from e
        try:
            from pyezvizapi.exceptions import EzvizAuthVerificationCode  # type: ignore
        except Exception:
            try:
                from pyezvizapi import EzvizAuthVerificationCode  # type: ignore
            except Exception:
                EzvizAuthVerificationCode = ()  # type: ignore

        with self._lock:
            if sms_code and self.client is not None:
                pass  # finishing a 2FA login on the existing client
            elif account and password:
                kwargs: dict[str, Any] = {"account": account, "password": password}
                if region:
                    kwargs["url"] = region
                try:
                    self.client = EzvizClient(on_token_updated=self._save_token, **kwargs)
                except TypeError:
                    self.client = EzvizClient(**kwargs)
            else:
                token = self._load_token()
                if not token:
                    raise BackendError("Not signed in yet.")
                try:
                    self.client = EzvizClient(token=token, on_token_updated=self._save_token)
                except TypeError:
                    self.client = EzvizClient(token=token)
            try:
                if sms_code:
                    self.client.login(sms_code=sms_code)
                else:
                    self.client.login()
            except Exception as e:  # noqa: BLE001
                if EzvizAuthVerificationCode and isinstance(e, EzvizAuthVerificationCode):
                    raise NeedsSmsCode(str(getattr(e, "reason", "")) or "Enter the code EZVIZ sent you.") from e
                if "verif" in type(e).__name__.lower() or "mfa" in str(e).lower():
                    raise NeedsSmsCode(str(e)) from e
                raise BackendError(f"Sign-in failed: {e}") from e
            try:
                self._save_token(self.client.export_token())
            except Exception:
                pass

    @property
    def signed_in(self) -> bool:
        return self.client is not None

    # ---- devices ----------------------------------------------------------
    def load_cameras(self) -> dict[str, Camera]:
        if not self.client:
            raise BackendError("Not signed in.")
        with self._lock:
            try:
                data = self.client.load_cameras(refresh=True)
            except TypeError:
                data = self.client.load_cameras()
        cams: dict[str, Camera] = {}
        items = data.items() if isinstance(data, dict) else [(d.get("serial"), d) for d in data]
        for serial, st in items:
            if not isinstance(st, dict):
                try:
                    st = dict(st)
                except Exception:
                    continue
            serial = str(serial or st.get("serial") or st.get("deviceSerial") or "")
            if not serial:
                continue
            status = st.get("status", st.get("online"))
            if isinstance(status, bool):
                online = status
            elif isinstance(status, (int, float)) or (isinstance(status, str) and status.isdigit()):
                online = int(status) == 1
            else:
                online = str(status).lower() in ("online", "true", "1")
            bat = st.get("battery_level")
            cams[serial] = Camera(
                serial=serial,
                name=str(st.get("name") or serial),
                online=online,
                local_ip=str(st.get("local_ip") or ""),
                rtsp_port=_to_int(st.get("local_rtsp_port") or 554, 554),
                battery=_to_int(bat, 0) if bat not in (None, "", -1) else None,
                category=str(st.get("device_sub_category") or st.get("device_category") or ""),
                raw=st,
            )
        cams.update(self.extra_cameras)
        self.cameras = cams
        return cams

    # ---- events -----------------------------------------------------------
    def _messages_page(self, s_type: int, date: str, limit: int, end_time="") -> dict:
        fn = getattr(self.client, "get_device_messages_list", None)
        if fn is None:
            raise BackendError("This pyezvizapi version has no message list API.")
        variants = [
            dict(serials=None, s_type=s_type, date=date, limit=limit, end_time=end_time),
            dict(serials=None, s_type=str(s_type), date=date, limit=limit, end_time=end_time),
            dict(s_type=s_type, date=date, limit=limit, end_time=end_time),
        ]
        last = None
        for kw in variants:
            try:
                with self._lock:
                    return fn(**kw)
            except TypeError as e:
                last = e
                continue
        raise BackendError(f"Could not read events: {last}")

    def fetch_events(self, day: dt.date | None = None, limit: int = 50, feeds=CATEGORY_FEEDS) -> list[Event]:
        """Events for one day, newest first, each labelled with a category."""
        if not self.client:
            raise BackendError("Not signed in.")
        date = (day or dt.date.today()).strftime("%Y%m%d")
        found: dict[str, Event] = {}
        errors = []
        for category, s_type in feeds:
            try:
                page = self._messages_page(s_type, date, limit)
            except Exception as e:  # one feed failing shouldn't sink the rest
                errors.append(f"{category}: {e}")
                continue
            for row in _find_list(page):
                if not isinstance(row, dict):
                    continue
                ev = self._row_to_event(row, category)
                if not ev:
                    continue
                prev = found.get(ev.key)
                if prev is None:
                    found[ev.key] = ev
                    continue
                keep, other = (ev, prev) if CATEGORY_PRIORITY[category] < CATEGORY_PRIORITY[prev.category] else (prev, ev)
                if not keep.pic and other.pic:  # most specific label, whichever row has the picture
                    keep.pic, keep.crypt = other.pic, other.crypt
                found[ev.key] = keep
        if not found and errors and len(errors) == len(feeds):
            raise BackendError("; ".join(errors))
        return sorted(found.values(), key=lambda e: e.time_ms, reverse=True)

    @staticmethod
    def _row_to_event(row: dict, category: str) -> Event | None:
        ext = row.get("ext") if isinstance(row.get("ext"), dict) else {}
        serial = str(row.get("deviceSerial") or row.get("serial") or ext.get("deviceSerial") or "")
        t = row.get("time") or ext.get("alarmStartTime") or row.get("alarmTime")
        tm = _parse_time(t)
        if not serial or tm is None:
            return None
        time_ms = _to_int(t) if str(t).isdigit() and _to_int(t) > 1e12 else int(tm.timestamp() * 1000)
        pic = row.get("pic") or row.get("defaultPic") or ""
        if not pic and ext.get("pics"):
            pic = str(ext["pics"]).split(";")[0]
        return Event(
            msg_id=str(row.get("msgId") or row.get("id") or f"{serial}-{time_ms}"),
            serial=serial,
            channel=_to_int(row.get("channel") or ext.get("channelNo") or 1, 1),
            time_ms=time_ms,
            category=category,
            title=str(row.get("title") or ""),
            detail=str(row.get("detail") or ""),
            pic=str(pic or ""),
            crypt=row.get("picCrypt"),
            raw=row,
        )

    # ---- images -----------------------------------------------------------
    def fetch_image(self, url: str, code: str = "", serial: str = "") -> bytes | None:
        """Download an alarm picture and decrypt it locally with the camera's
        sticker code. We deliberately don't ask the EZVIZ cloud for the key:
        that makes EZVIZ email/text you a "device encryption" security code."""
        if not url:
            return None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HomeCam/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
        except Exception:
            return None
        if is_image(raw):
            return raw
        if not code:
            return None  # encrypted and no code saved: the UI asks for it
        if self.client is not None and hasattr(self.client, "download_alarm_image"):
            try:  # an explicit key stops the library asking EZVIZ for one
                out = self.client.download_alarm_image(url, serial or None, encryption_key=code)
                if is_image(out):
                    return out
            except Exception:
                pass
        try:
            from pyezvizapi.devices.images import decode_image_records  # type: ignore
            for rec in decode_image_records(raw, code):
                if is_image(rec.image_data):
                    return rec.image_data
        except Exception:
            pass
        for mod in ("pyezvizapi.utils", "pyezvizapi"):
            try:
                decrypt_image = getattr(__import__(mod, fromlist=["decrypt_image"]), "decrypt_image")
                out = decrypt_image(raw, code)
                if is_image(out):
                    return out
            except Exception:
                continue
        return None

    # ---- push (optional) ----------------------------------------------------
    def start_push(self, on_message: Callable[[Any], None]) -> bool:
        if not self.client:
            return False
        try:
            self._push = self.client.get_mqtt_client(on_message_callback=on_message)
            self._push.connect()
            return True
        except Exception:
            self._push = None
            return False

    def check_push(self) -> bool:
        if not self._push:
            return False
        try:
            self._push.raise_if_failed()
            return True
        except Exception:
            self.stop_push()
            return False

    def stop_push(self) -> None:
        if self._push:
            try:
                self._push.stop()
            except Exception:
                pass
        self._push = None

    # ---- CLI helpers (cloud clips, live proxy, defence mode) ------------------
    def cli_base(self, json_out: bool = True) -> list[str]:
        if getattr(sys, "frozen", False):  # installed: the console helper next to HomeCam.exe
            cmd = [str(Path(sys.executable).with_name("homecam-cli.exe"))]
        else:
            cmd = [sys.executable, str(Path(__file__).with_name("ezcli.py"))]
        cmd += ["--token-file", str(token_path()), "--save-token"]
        if json_out:
            cmd.append("--json")
        return cmd

    def run_cli(self, args: list[str], timeout: int = 120, json_out: bool = True, key_serial: str = "",
                extra_env: dict | None = None, on_progress=None):
        env = self.cli_env(key_serial)
        env.update(extra_env or {})
        if on_progress is None:
            proc = subprocess.run(
                self.cli_base(json_out) + args,
                capture_output=True, text=True, timeout=timeout,
                creationflags=CREATE_NO_WINDOW, env=env,
            )
        else:
            proc = self._run_cli_live(self.cli_base(json_out) + args, env, timeout, on_progress)
        if proc.returncode != 0 or "HOMECAM:" in (proc.stderr or ""):
            try:
                from .config import logs_dir
                with open(logs_dir() / "cli.log", "a", encoding="utf-8") as f:
                    f.write(f"\n=== {dt.datetime.now():%Y-%m-%d %H:%M:%S} {' '.join(args[:3])} rc={proc.returncode}\n")
                    f.write((proc.stderr or "")[-6000:])
            except Exception:
                pass
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise BackendError(msg[-1] if msg else f"pyezvizapi exited with {proc.returncode}")
        out = proc.stdout.strip()
        if not json_out:
            return out
        try:
            return json.loads(out) if out else None
        except json.JSONDecodeError:
            # some commands print a banner before the JSON
            start = min([i for i in (out.find("["), out.find("{")) if i >= 0] or [0])
            return json.loads(out[start:])

    @staticmethod
    def _run_cli_live(cmd, env, timeout, on_progress):
        """Like subprocess.run, but passes HOMECAM_PROGRESS lines to on_progress(got, total)."""
        import threading as _th
        import time as _time
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             creationflags=CREATE_NO_WINDOW, env=env)
        out_parts: list[str] = []
        t = _th.Thread(target=lambda: out_parts.append(p.stdout.read()), daemon=True)
        t.start()
        err_lines = []
        deadline = _time.time() + timeout
        for line in p.stderr:
            if line.startswith("HOMECAM_PROGRESS"):
                try:
                    _, got, total = line.split()
                    on_progress(int(got), int(total))
                except Exception:
                    pass
            else:
                err_lines.append(line)
            if _time.time() > deadline:
                p.kill()
                break
        p.wait(timeout=30)
        t.join(5)

        class _R:
            pass
        r = _R()
        r.returncode, r.stdout, r.stderr = p.returncode, "".join(out_parts), "".join(err_lines)
        return r

    def fetch_cam_key(self, serial: str, sms_code: str = "") -> str:
        """Ask EZVIZ for a camera's encryption key. Without sms_code EZVIZ sends
        a security code by email/SMS and NeedsSmsCode is raised; call again with it."""
        if not self.client:
            raise BackendError("Not signed in.")
        try:
            with self._lock:
                key = self.client.get_cam_key(serial, smscode=sms_code or None, max_retries=1)
        except Exception as e:  # noqa: BLE001
            if "verif" in type(e).__name__.lower() or "mfa" in str(e).lower():
                raise NeedsSmsCode("EZVIZ has sent you a security code by email or text.") from e
            raise BackendError(str(e)) from e
        if not key:
            raise BackendError("EZVIZ didn't return a key.")
        return str(key)

    # ---- CloudPlay listing ---------------------------------------------------------
    def _cloud_page(self, serial: str, channel: int, limit: int, extra: dict | None = None) -> dict:
        from pyezvizapi import client as _c  # type: ignore
        params = {"deviceSerial": serial, "channelNo": channel, "limit": limit, "videoType": 2,
                  "supportMultiChannelSharedService": 0}
        params.update(extra or {})
        with self._lock:
            return self.client._request_json("GET", _c.API_ENDPOINT_CLOUD_VIDEOS_LIST, params=params,
                                             retry_401=True)

    def _parse_clips(self, serial: str, data) -> list[CloudClip]:
        clips = []
        for row in _find_list(data):
            if not isinstance(row, dict):
                continue
            seq = row.get("seqId") or row.get("seq_id") or row.get("fileId") or row.get("id")
            if seq in (None, ""):
                continue
            start = _parse_time(row.get("startTime") or row.get("start_time") or row.get("beginTime"))
            end = _parse_time(row.get("endTime") or row.get("end_time") or row.get("stopTime"))
            if start and not end and row.get("videoLong"):
                end = start + dt.timedelta(milliseconds=_to_int(row.get("videoLong")))
            clips.append(CloudClip(serial=serial, seq_id=str(seq), start=start, end=end,
                                   size=_to_int(row.get("fileSize") or row.get("file_size") or 0),
                                   cover=str(row.get("coverPic") or row.get("cover_pic") or row.get("pic") or ""),
                                   raw=row))
        return clips

    # ways EZVIZ might accept "give me clips older than X" — HomeCam remembers the one that works
    _PAGING = [
        ("fileIndex", lambda t, day0, c=None: {"fileIndex": c.raw.get("fileIndex")} if c and c.raw.get("fileIndex") is not None else {}),
        ("startIndex", lambda t, day0, c=None: {"startIndex": c.raw.get("fileIndex")} if c and c.raw.get("fileIndex") is not None else {}),
        ("lastFileIndex", lambda t, day0, c=None: {"lastFileIndex": c.raw.get("fileIndex")} if c and c.raw.get("fileIndex") is not None else {}),
        ("index", lambda t, day0, c=None: {"index": c.raw.get("fileIndex")} if c and c.raw.get("fileIndex") is not None else {}),
        ("offset20", lambda t, day0, c=None: {"offset": 20}),
        ("page1", lambda t, day0, c=None: {"page": 1}),
        ("pageNo2", lambda t, day0, c=None: {"pageNo": 2}),
        ("lastCreateTime", lambda t, day0, c=None: {"lastCreateTime": c.raw.get("createTime")} if c and c.raw.get("createTime") else {}),
        ("createTime", lambda t, day0, c=None: {"createTime": c.raw.get("createTime")} if c and c.raw.get("createTime") else {}),
        ("endTime=createTime", lambda t, day0, c=None: {"endTime": c.raw.get("createTime")} if c and c.raw.get("createTime") else {}),
        ("stopTime=start", lambda t, day0, c=None: {"stopTime": c.raw.get("startTime")} if c else {}),
        ("lastSeqId", lambda t, day0, c=None: {"lastSeqId": c.seq_id} if c else {}),
        ("seqId", lambda t, day0, c=None: {"seqId": c.seq_id} if c else {}),
        ("startSeqId", lambda t, day0, c=None: {"startSeqId": c.seq_id} if c else {}),
        ("endSeqId", lambda t, day0, c=None: {"endSeqId": c.seq_id} if c else {}),
        ("maxSeqId", lambda t, day0, c=None: {"maxSeqId": c.seq_id} if c else {}),
        ("lastSeq", lambda t, day0, c=None: {"lastSeq": c.seq_id} if c else {}),
        ("seq+stop", lambda t, day0, c=None: {"seqId": c.seq_id, "stopTime": c.raw.get("startTime")} if c else {}),
        ("stop_iso", lambda t, day0, c=None: {"startTime": day0.strftime("%Y-%m-%dT%H:%M:%S"),
                                      "stopTime": t.strftime("%Y-%m-%dT%H:%M:%S")}),
        ("stop_only_iso", lambda t, day0, c=None: {"stopTime": t.strftime("%Y-%m-%dT%H:%M:%S")}),
        ("stop_ms", lambda t, day0, c=None: {"startTime": int(day0.timestamp() * 1000), "stopTime": int(t.timestamp() * 1000)}),
        ("stop_only_ms", lambda t, day0, c=None: {"stopTime": int(t.timestamp() * 1000)}),
        ("stop_str", lambda t, day0, c=None: {"startTime": day0.strftime("%Y-%m-%d %H:%M:%S"),
                                      "stopTime": t.strftime("%Y-%m-%d %H:%M:%S")}),
        ("endTime_ms", lambda t, day0, c=None: {"endTime": int(t.timestamp() * 1000)}),
        ("range_ms", lambda t, day0, c=None: {"startTime": int(day0.timestamp() * 1000), "endTime": int(t.timestamp() * 1000)}),
        ("endTime_str", lambda t, day0, c=None: {"endTime": t.strftime("%Y-%m-%d %H:%M:%S")}),
        ("range_str", lambda t, day0, c=None: {"startTime": day0.strftime("%Y-%m-%d %H:%M:%S"),
                                       "endTime": t.strftime("%Y-%m-%d %H:%M:%S")}),
        ("beginTime_ms", lambda t, day0, c=None: {"beginTime": int(day0.timestamp() * 1000), "endTime": int(t.timestamp() * 1000)}),
        ("searchTime_ms", lambda t, day0, c=None: {"searchTime": int(t.timestamp() * 1000)}),
        ("lastTime_ms", lambda t, day0, c=None: {"lastTime": int(t.timestamp() * 1000)}),
    ]

    def _probe_cloud_list(self, serial: str, channel: int, day) -> None:
        """One-off diagnostics: how does EZVIZ's clip list react to limits and
        time parameters? Results go to logs\\homecam.log (no keys or URLs)."""
        from .config import log
        day = day or dt.date.today()
        day0 = dt.datetime.combine(day, dt.time.min)
        day1 = day0 + dt.timedelta(days=1)

        def summary(tag, extra=None, limit=100):
            try:
                page = self._cloud_page(serial, channel, limit, extra)
                cl = self._parse_clips(serial, page)
                span = [c.start for c in cl if c.start]
                log(f"PROBE {tag}: {len(cl)} clips"
                    + (f" {min(span):%d %b %H:%M}–{max(span):%d %b %H:%M}" if span else "")
                    + (f" meta={page.get('meta')}" if isinstance(page, dict) else ""))
            except Exception as e:  # noqa: BLE001
                log(f"PROBE {tag}: error {e}")

        for lim in (5, 20, 50, 200, 500):
            summary(f"limit={lim}", limit=lim)
        ms0, ms1 = int(day0.timestamp() * 1000), int(day1.timestamp() * 1000)
        for tag, extra in (
            ("start/end ms", {"startTime": ms0, "endTime": ms1}),
            ("start/end str", {"startTime": day0.strftime("%Y-%m-%d %H:%M:%S"),
                               "endTime": day1.strftime("%Y-%m-%d %H:%M:%S")}),
            ("start/end compact", {"startTime": day0.strftime("%Y%m%d%H%M%S"),
                                   "endTime": day1.strftime("%Y%m%d%H%M%S")}),
            ("searchDate", {"searchDate": day.strftime("%Y-%m-%d")}),
            ("date", {"date": day.strftime("%Y%m%d")}),
            ("videoType=0", {"videoType": 0}), ("videoType=1", {"videoType": 1}),
            ("videoType=3", {"videoType": 3}), ("videoType=-1", {"videoType": -1}),
            ("offset=3", {"offset": 3}), ("pageStart=1", {"pageStart": 1, "pageSize": 50}),
            ("lastSeqId", {"lastSeqId": "0"}),
        ):
            summary(tag, extra)
        self.cfg.set("cloud_probe_done", True)

    def _probe_cloud_list2(self, serial: str, channel: int, day) -> None:
        from .config import log
        day = day or dt.date.today()
        day0 = dt.datetime.combine(day, dt.time.min)
        mid = day0 + dt.timedelta(hours=22)
        for name, make in self._PAGING[7:12]:
            try:
                cl = self._parse_clips(serial, self._cloud_page(serial, channel, 20, make(mid, day0, None)))
                span = [c.start for c in cl if c.start]
                log(f"PROBE2 {name}: {len(cl)} clips"
                    + (f" {min(span):%d %b %H:%M}–{max(span):%d %b %H:%M}" if span else ""))
            except Exception as e:  # noqa: BLE001
                log(f"PROBE2 {name}: error {e}")
        try:
            with self._lock:
                res = self.client.search_records(serial, channel, serial, day0.strftime("%Y-%m-%dT%H:%M:%S"),
                                                 (day0 + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                                                 size=100)
            recs = res.get("records") if isinstance(res, dict) else None
            keys = sorted(recs[0].keys()) if recs and isinstance(recs[0], dict) else []
            log(f"PROBE2 records: {len(recs or [])} records; top fields {sorted(res.keys()) if isinstance(res, dict) else '?'}; "
                f"record fields {keys}; first={ {k: recs[0].get(k) for k in keys if 'Time' in k or 'type' in k.lower()} if keys else ''}")
        except Exception as e:  # noqa: BLE001
            log(f"PROBE2 records: error {e}")
        self.cfg.set("cloud_probe2_done", True)

    def list_cloud_clips(self, serial: str, channel: int = 1, limit: int = 20,
                         day: dt.date | None = None) -> list[CloudClip]:
        """CloudPlay clips, newest first. With day=, keeps paging back until that
        whole day is covered."""
        from .config import log
        if not self.client:
            raise BackendError("Not signed in.")
        first = self._cloud_page(serial, channel, limit)
        found = {c.key: c for c in self._parse_clips(serial, first)}
        extra_keys = {k: (v if not isinstance(v, (list, dict)) else f"<{type(v).__name__}>")
                      for k, v in (first.items() if isinstance(first, dict) else [])}
        groups: dict = {}
        for c in found.values():
            if c.start:
                lo, hi = groups.get(c.seq_id, (c.start, c.start))
                groups[c.seq_id] = (min(lo, c.start), max(hi, c.start))
        log(f"{serial}: clip blocks " + ", ".join(f"{k}: {a:%H:%M}–{b:%H:%M}" for k, (a, b) in groups.items()))
        rows = _find_list(first)
        row_keys = sorted(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
        span = [c.start for c in found.values() if c.start]
        log(f"{serial}: cloud list returned {len(found)} clips"
            + (f" ({min(span):%d %b %H:%M} – {max(span):%d %b %H:%M})" if span else "")
            + f"; response fields {extra_keys}; clip fields {row_keys}")
        if not self.cfg.get("cloud_probe2_done"):
            self._probe_cloud_list2(serial, channel, day)
        if day is None or not found:
            return sorted(found.values(), key=lambda c: c.start or dt.datetime.min, reverse=True)

        day0 = dt.datetime.combine(day, dt.time.min)
        styles = self._PAGING
        known = self.cfg.get("cloud_paging")
        if known:
            styles = [s for s in self._PAGING if s[0] == known] + [s for s in self._PAGING if s[0] != known]
        for _ in range(40):  # bounded paging
            dated = [c for c in found.values() if c.start]
            if not dated:
                break
            oldest_clip = min(dated, key=lambda c: c.start)
            oldest = oldest_clip.start
            log(f"{serial}: oldest listed clip {oldest:%d %b %H:%M:%S} fileIndex={oldest_clip.raw.get('fileIndex')!r} "
                f"createTime={oldest_clip.raw.get('createTime')!r} startTime={oldest_clip.raw.get('startTime')!r}")
            if oldest <= day0:
                break  # the whole day is covered
            progressed = False
            for name, make in styles:
                try:
                    extra = make(oldest, day0, oldest_clip)
                    if not extra:
                        continue
                    page = self._cloud_page(serial, channel, limit, extra)
                except Exception as e:  # noqa: BLE001
                    log(f"{serial}: cloud paging '{name}' failed: {e}")
                    continue
                new = [c for c in self._parse_clips(serial, page) if c.key not in found]
                older = [c for c in new if c.start and c.start < oldest]
                if older:
                    for c in new:
                        found[c.key] = c
                    if self.cfg.get("cloud_paging") != name:
                        self.cfg.set("cloud_paging", name)
                        log(f"{serial}: cloud paging works with '{name}'")
                    styles = [(name, make)]
                    progressed = True
                    break
            if not progressed:
                log(f"{serial}: couldn't page further back than {oldest}")
                break
        return sorted(found.values(), key=lambda c: c.start or dt.datetime.min, reverse=True)

    def event_clip(self, ev: "Event", known: list[CloudClip]) -> CloudClip | None:
        """A clip EZVIZ won't list (older than its newest 20): build the request
        from the event's own timing and the storage block of the nearest known clip."""
        ext = ev.raw.get("ext") if isinstance(ev.raw.get("ext"), dict) else {}
        templates = [c for c in known if c.start and c.serial == ev.serial]
        if not templates:
            return None
        when = ev.when
        tpl = min(templates, key=lambda c: abs((c.start - when).total_seconds()))

        def secs(v, default):
            n = _to_int(v, default)
            return n / 1000 if n > 600 else n

        start = when - dt.timedelta(seconds=secs(ext.get("preTime"), 5))
        end = when + dt.timedelta(seconds=max(15, secs(ext.get("delayTime"), 20)))
        found = self._details_by_time(ev.serial, ev.channel or 1, start, end, tpl)
        if found is not None:
            return found
        raw = dict(tpl.raw)
        st = tpl.raw.get("startTime")
        if isinstance(st, (int, float)) or (isinstance(st, str) and st.isdigit()):
            raw["startTime"] = int(start.timestamp() * 1000)
            raw["stopTime"] = int(end.timestamp() * 1000)
        else:
            raw["startTime"] = start.strftime("%Y-%m-%d %H:%M:%S")
            raw["stopTime"] = end.strftime("%Y-%m-%d %H:%M:%S")
        raw["videoLong"] = int((end - start).total_seconds() * 1000)
        raw.pop("coverPic", None)
        raw.pop("fileSize", None)
        raw["_homecam_synthetic"] = True
        return CloudClip(serial=ev.serial, seq_id=tpl.seq_id, start=start, end=end, size=0, cover="", raw=raw)

    def event_video(self, ev: "Event", out_dir: Path) -> Path | None:
        """The short video EZVIZ attaches to some alerts ('tiny video'), which the
        EZVIZ app shows for events that have no CloudPlay recording."""
        from .config import log

        def strings(o, path=""):
            if isinstance(o, dict):
                for k, v in o.items():
                    yield from strings(v, f"{path}.{k}")
            elif isinstance(o, list):
                for i, v in enumerate(o):
                    yield from strings(v, f"{path}[{i}]")
            elif isinstance(o, str):
                yield path, o

        att = ev.raw.get("attachments")
        def shape(o):
            if isinstance(o, dict):
                return {k: shape(v) for k, v in o.items()}
            if isinstance(o, list):
                return [shape(v) for v in o[:3]]
            if isinstance(o, str) and o.startswith("http"):
                return "<url " + o.split("?")[0].rsplit("/", 1)[-1][-24:] + ">"
            return o if not isinstance(o, str) or len(o) < 40 else f"<{len(o)} chars>"
        log(f"event video {ev.serial} {ev.when}: attachments {str(shape(att))[:900]}")
        ext = ev.raw.get("ext") if isinstance(ev.raw.get("ext"), dict) else {}
        urls = [(p, u) for p, u in strings({"attachments": att, "ext": ext}) if u.startswith("http")
                and not any(x in u.lower().split("?")[0] for x in (".jpg", ".jpeg", ".png"))]
        out_dir.mkdir(parents=True, exist_ok=True)
        base = out_dir / f"{ev.serial}_{ev.when:%Y%m%d_%H%M%S}_alert"
        cached = base.with_suffix(".m4v")
        if cached.exists() and cached.stat().st_size > 0:
            return cached  # already fetched — never rewrite a file that may be open
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        def variants(url):
            """The link as given, then with any picture/video switch flipped to video."""
            yield "as given", url
            parts = urlsplit(url)
            q = parse_qsl(parts.query, keep_blank_values=True)
            safe = {k: v for k, v in q if k in ("cn", "isEncrypted", "isCloudStored", "ct", "lc", "bn", "isDevVideo")}
            log(f"event video link: host={parts.netloc} path=…{parts.path[-30:]} "
                f"settings={[k for k, _ in q]} values={safe}")
            keys = [k for k, _ in q]

            def with_(**changes):
                q2 = [(k, str(changes[k]) if k in changes else v) for k, v in q]
                q2 += [(k, str(v)) for k, v in changes.items() if k not in keys]
                return urlunsplit(parts._replace(query=urlencode(q2)))

            # EZVIZ's replies showed fileType chooses what comes back (1 = cover picture)
            for ft in ("2", "3", "0", "4", "5", "6"):
                yield f"fileType={ft}", with_(fileType=ft)
            for i, (k, v) in enumerate(q):
                lv = v.lower()
                for a, b in (("pic", "video"), ("image", "video"), ("jpg", "mp4"), ("img", "video"),
                             ("0", "1"), ("1", "2")):
                    if lv == a and k.lower() in ("type", "filetype", "mediatype", "format", "ft", "t", "kind"):
                        q2 = list(q)
                        q2[i] = (k, b)
                        yield f"{k}={b}", urlunsplit(parts._replace(query=urlencode(q2)))


        def fetch(url, signed_in):
            if signed_in and self.client is not None and getattr(self.client, "_session", None) is not None:
                r = self.client._session.get(url, timeout=30)
                return r.content, r.headers.get("Content-Type", "")
            req = urllib.request.Request(url, headers={"User-Agent": "HomeCam/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read(), r.headers.get("Content-Type", "")

        attempts = []
        for where, url in urls:
            for label, u in variants(url):
                for signed in ((True, False) if label == "as given" else (True,)):
                    attempts.append((f"{where} [{label}{', signed in' if signed else ''}]", u, signed))
        picture = None
        for where, url, signed in attempts:
            try:
                data, ctype = fetch(url, signed)
            except Exception as e:  # noqa: BLE001
                log(f"event video {where}: download failed {e}")
                continue
            magic = data[:12].hex()
            note = ""
            if data[:1] == b"{" and len(data) < 400:
                note = " reply=" + data.decode("utf-8", "replace")[:200]
            log(f"event video {where}: {len(data)} bytes, type={ctype}, starts {magic}{note}")
            if len(data) < 2048:
                continue
            mp4 = base.with_suffix(".m4v")  # its own name, so an older failed file can't clash
            if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
                picture = picture or data  # a still — keep trying for the video
                continue
            if data[4:8] == b"ftyp":
                mp4.write_bytes(data)
                return mp4
            raw = base.with_suffix(".bin")
            raw.write_bytes(data)
            if remux_to_mp4(raw, mp4):
                raw.unlink(missing_ok=True)
                return mp4
            # encrypted Hikvision/EZVIZ stream: decrypt with the camera key, then remux
            ps = base.with_suffix(".ps")
            try:
                self.run_cli(["cloud_video_decrypt", "--serial", ev.serial, "--input", str(raw),
                              "--output", str(ps)], json_out=False, key_serial=ev.serial)
                if remux_to_mp4(ps, mp4):
                    raw.unlink(missing_ok=True)
                    ps.unlink(missing_ok=True)
                    return mp4
            except Exception as e:  # noqa: BLE001
                log(f"event video {where}: decrypt failed {e}")
        # the EZVIZ app's "Playback" for these alerts streams the camera's own
        # recording through the cloud — try that before settling for the picture
        try:
            rec = self.device_recording(ev, out_dir)
            if rec:
                return rec
        except Exception as e:  # noqa: BLE001
            log(f"camera recording for {ev.when}: {e}")
        if picture:
            jpg = base.with_suffix(".jpg")
            if not jpg.exists():
                jpg.write_bytes(picture)
            return jpg
        return None

    def device_recording(self, ev: "Event", out_dir: Path) -> Path | None:
        """Find and download the camera-side recording covering an alert, the
        same way the EZVIZ app's Playback does (record search + cloud playback)."""
        from .config import log
        tz = self.cfg.get("timezone") or "Europe/London"
        when_utc = ev.when.astimezone(dt.timezone.utc)
        begin = (when_utc - dt.timedelta(seconds=30)).strftime("%Y%m%dT%H%M%SZ")
        end = (when_utc + dt.timedelta(seconds=60)).strftime("%Y%m%dT%H%M%SZ")
        work = out_dir / f".rec_{ev.serial}_{ev.when:%Y%m%d_%H%M%S}"
        work.mkdir(parents=True, exist_ok=True)
        catalog = work / "catalog.json"
        mp4 = out_dir / f"{ev.serial}_{ev.when:%Y%m%d_%H%M%S}_playback.m4v"
        if mp4.exists() and mp4.stat().st_size > 0:
            return mp4
        last_err = ""
        for channel in ("0", "1"):
            try:
                self.run_cli(["recordings", "list", "--source", "cloud-sd-v2", "--serial", ev.serial,
                              "--channel", channel, "--begin-time", begin, "--end-time", end,
                              "--timezone", tz, "--catalog", str(catalog)],
                             json_out=False, key_serial=ev.serial, timeout=120)
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                log(f"camera recording list (channel {channel}): {e}")
                continue
            try:
                cat = json.loads(catalog.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                log(f"camera recording catalog unreadable: {e}")
                continue
            recs = cat.get("recordings") or cat.get("intervals") or cat.get("records") or _find_list(cat)
            log(f"camera recording list (channel {channel}): {len(recs)} recording(s); catalog fields "
                f"{sorted(cat.keys()) if isinstance(cat, dict) else type(cat).__name__}; first="
                f"{ {k: v for k, v in (recs[0].items() if recs and isinstance(recs[0], dict) else []) if 'time' in k.lower() or 'begin' in k.lower() or 'end' in k.lower() or 'start' in k.lower()} }")
            if not recs:
                continue
            before = set(work.rglob("*"))
            try:
                self.run_cli(["recordings", "download", "--catalog", str(catalog), "--source", "cloud-playback",
                              "--output", str(work / "out"), "--max-clips", "3", "--max-bytes", str(80 * 1024 * 1024),
                              "--transfer-timeout", "90"],
                             json_out=False, key_serial=ev.serial, timeout=400)
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                log(f"camera recording download: {e}")
            media = [p for p in work.rglob("*") if p.is_file() and p not in before
                     and p.suffix.lower() not in (".json", ".tmp", ".part") and p.stat().st_size > 4096]
            log(f"camera recording files: {[f'{p.name} ({p.stat().st_size} B)' for p in media]}")
            for f in sorted(media, key=lambda p: p.stat().st_size, reverse=True):
                if remux_to_mp4(f, mp4):
                    return mp4
        if last_err:
            raise BackendError(last_err)
        return None

    def _details_by_time(self, serial, channel, start, end, tpl) -> CloudClip | None:
        """Ask EZVIZ's clip-details lookup for a time window without knowing the
        storage block. Returns a real clip descriptor if EZVIZ resolves it."""
        from .config import log
        fmt = (lambda d: int(d.timestamp() * 1000)) if isinstance(tpl.raw.get("startTime"), (int, float)) \
            else (lambda d: d.strftime("%Y-%m-%d %H:%M:%S"))
        for label, seq in (("blank", ""), ("zero", 0), ("neighbour", tpl.seq_id)):
            try:
                with self._lock:
                    res = self.client.get_cloud_video_details(
                        serial, channel, [{"seqId": seq, "startTime": fmt(start), "stopTime": fmt(end),
                                           "storageVersion": tpl.raw.get("storageVersion", 2)}])
            except Exception as e:  # noqa: BLE001
                log(f"details-by-time ({label}): error {e}")
                continue
            vids = res.get("videos") if isinstance(res, dict) else None
            v = vids[0] if vids and isinstance(vids[0], dict) else None
            log(f"details-by-time ({label}): " + (f"seqId={v.get('seqId')} start={v.get('startTime')} "
                                                   f"stop={v.get('stopTime')} size={v.get('fileSize')}" if v else f"{res}"[:200]))
            if v and v.get("seqId") not in (None, "", 0, "0", tpl.seq_id):
                clips = self._parse_clips(serial, {"videos": [v]})
                if clips:
                    return clips[0]
        return None

    def download_cloud_clip(self, clip: CloudClip, out_dir: Path, channel: int = 1, progress=None) -> Path:
        """Download (and decrypt) a CloudPlay clip, then remux it to .mp4 when
        possible so it plays and seeks properly."""
        stamp = clip.start.strftime("%Y%m%d_%H%M%S") if clip.start else clip.seq_id
        base = out_dir / f"{clip.serial}_{stamp}_{clip.seq_id}"
        mp4 = base.with_suffix(".mp4")
        if mp4.exists() and mp4.stat().st_size > 0:
            return mp4
        ps = base.with_suffix(".ps")
        tmp = base.with_suffix(".tmp")
        known = self.cfg.cam(clip.serial).get("clip_decode") or "auto"
        plain = known == "none"
        own = known == "homecam"
        if plain or own:
            known = "auto"  # the CLI needs a value; the undecrypted copy is used instead
        self.run_cli(["cloud_video_download", "--serial", clip.serial, "--channel", str(channel),
                      "--seq-id", clip.seq_id, "--output", str(ps), "--encrypted-output", str(tmp),
                      "--timeout", "20", "--limit", "200", "--decrypt-codec", known]
                     , timeout=600, json_out=False, key_serial=clip.serial,
                     extra_env={"HOMECAM_CLIP_BYTES": str(clip.size or ""),
                                "HOMECAM_CLIP_JSON": json.dumps(clip.raw, default=str)},
                     on_progress=progress)
        if progress:
            progress(-1, 0)  # finishing up (converting to MP4)
        try:
            if plain and tmp.exists():
                shutil.copyfile(tmp, ps)  # stored unencrypted: skip the decrypted copy
            elif own and tmp.exists() and self.cfg.code(clip.serial):
                from .psdecrypt import decrypt_ps
                ps.write_bytes(decrypt_ps(tmp.read_bytes(), self.cfg.code(clip.serial)))
            if not ps.exists():
                raise BackendError("Download finished but no file was written.")
            if remux_to_mp4(ps, mp4, clip.duration_s) and video_decodes(mp4):
                return mp4
            mp4.unlink(missing_ok=True)
            if not tmp.exists():
                raise BackendError("The clip downloaded but its video couldn't be decoded.")
            # The video didn't decrypt properly with that setting (seen with the
            # battery camera's H.265 clips): try the other decrypt modes on the
            # copy we already have — no second download.
            code = self.cfg.code(clip.serial) or ""
            attempts = [(None, c) for c in ("hevc", "h264", "hevc-encrypted-header",
                                            "h264-encrypted-header", "h264-clear-header", "auto")
                        if c != known]
            seen = {code}
            for variant in (code.strip(), code.upper(), code.lower()):  # a mistyped case or space
                if variant and variant not in seen:
                    seen.add(variant)
                    attempts += [(variant, "auto"), (variant, "hevc")]
            # Cloud storage may hold the video unencrypted even when the camera
            # encrypts its live stream: try the downloaded data untouched first.
            ps.unlink(missing_ok=True)
            shutil.copyfile(tmp, ps)
            if remux_to_mp4(ps, mp4, clip.duration_s) and video_decodes(mp4):
                log(f"{clip.serial}: clip video is stored unencrypted; no decrypting from now on")
                self.cfg.set_cam(clip.serial, {"clip_decode": "none"})
                return mp4
            mp4.unlink(missing_ok=True)
            # HomeCam's own decrypter (handles cloud clips the library skips)
            code_now = self.cfg.code(clip.serial) or ""
            if code_now:
                from .psdecrypt import decrypt_ps
                ps.write_bytes(decrypt_ps(tmp.read_bytes(), code_now))
                if remux_to_mp4(ps, mp4, clip.duration_s) and video_decodes(mp4):
                    log(f"{clip.serial}: clip decrypted by HomeCam's own decrypter; using it from now on")
                    self.cfg.set_cam(clip.serial, {"clip_decode": "homecam"})
                    return mp4
                mp4.unlink(missing_ok=True)
            for variant, codec in attempts:
                ps.unlink(missing_ok=True)
                try:
                    self.run_cli(["cloud_video_decrypt", "--input", str(tmp), "--output", str(ps),
                                  "--serial", clip.serial, "--decrypt-codec", codec],
                                 timeout=120, json_out=False, key_serial=clip.serial,
                                 extra_env={"HOMECAM_CAM_KEY": variant} if variant else None)
                except BackendError as e:
                    log(f"{clip.serial}: clip decrypt as {codec} failed: {e}")
                    continue
                if ps.exists() and remux_to_mp4(ps, mp4, clip.duration_s) and video_decodes(mp4):
                    if variant:
                        log(f"{clip.serial}: clip decrypts only with a differently-cased/trimmed code; "
                            "fixing the saved code")
                        self.cfg.set_code(clip.serial, variant)
                    log(f"{clip.serial}: clip video decrypts as {codec} (was {known}); remembering that")
                    self.cfg.set_cam(clip.serial, {"clip_decode": codec})
                    return mp4
                mp4.unlink(missing_ok=True)
            log(f"{clip.serial}: clip video wouldn't decrypt; {self._key_check(clip)}")
            try:
                log(f"{clip.serial}: crypto probe: {crypto_probe(tmp.read_bytes(), self.cfg.code(clip.serial) or '')}")
            except Exception as e:  # diagnostics only
                log(f"{clip.serial}: crypto probe failed: {e}")
            raise BackendError("The clip downloaded but its video wouldn't decrypt. "
                               "Check this camera's encryption code in Settings → Cameras.")
        finally:
            ps.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)

    def _key_check(self, clip: CloudClip) -> str:
        """Does the saved code match the key EZVIZ used for this clip? Compares
        hashes only: the code itself is never written to the log."""
        import hashlib
        raw = clip.raw or {}
        want = str(raw.get("keyChecksum") or "").lower()
        info = f"crypt={raw.get('crypt')!r} storageVersion={raw.get('storageVersion')!r} " \
               f"videoType={raw.get('videoType')!r} keyChecksum={'set' if want else 'none'}"
        code = self.cfg.code(clip.serial) or ""
        if not want or not code:
            return info + (" (no code saved)" if not code else "")
        md = lambda b: hashlib.md5(b).hexdigest()
        for label, k in (("as saved", code), ("upper", code.upper()), ("lower", code.lower()),
                         ("trimmed", code.strip())):
            kb = k.encode()
            for how, h in (("md5", md(kb)), ("md5(md5)", md(md(kb).encode())),
                           ("sha256", hashlib.sha256(kb).hexdigest())):
                if want in (h, h[:len(want)]):
                    return info + f"; saved code matches the clip's key ({label}, {how})"
        return info + "; saved code does NOT match the clip's key checksum"

    def set_defence_mode(self, mode: str) -> None:
        self.run_cli(["home_defence_mode", "--mode", mode], json_out=False)

    def proxy_command(self, serial: str, channel: int, port: int, decode: str = "auto") -> list[str]:
        """decode: 'none' (video isn't encrypted) or a --decrypt-codec value
        ('auto', 'h264', 'hevc', 'h264-encrypted-header', 'hevc-encrypted-header')."""
        cmd = self.cli_base(json_out=False) + [
            "stream", "proxy", "--serial", serial, "--channel", str(channel),
            "--listen-port", str(port), "--ffmpeg-path", ffmpeg_exe(),
        ]
        if decode != "none":
            cmd += ["--decrypt-video", "--decrypt-codec", decode]
        return cmd

    # ---- EZVIZ-app-style LAN view (no RTSP needed) --------------------------------------
    # The EZVIZ app's "LAN" mode asks EZVIZ's cloud (CAS) for a short-lived local
    # access key and the camera's LAN address, then streams straight from the camera
    # on ports 9010/9020 using Hikvision's own protocol. pyezvizapi implements both
    # steps: `stream local-sdk-keys` and `stream local-sdk-dump`.
    LAN_MODES = {
        "plain": [],
        "plain-decrypt": ["--decrypt-video"],
        "ecdh": ["--local-sdk-ecdh"],
        "ecdh-decrypt": ["--local-sdk-ecdh", "--decrypt-video"],
    }

    def _lan_dir(self) -> Path:
        from .config import cache_dir
        d = cache_dir() / "lan"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def lan_credentials(self, serial: str, refresh: bool = False) -> tuple[Path, dict]:
        """Blocking. LAN address + local access key for a camera (kept for this session
        in a private file; HomeCam deletes them when it closes)."""
        locks = self.__dict__.setdefault("_lan_locks", {})
        with locks.setdefault(serial, threading.Lock()):  # one fetch at a time per camera
            return self._lan_credentials(serial, refresh)

    def _lan_credentials(self, serial: str, refresh: bool) -> tuple[Path, dict]:
        path = self._lan_dir() / f"{serial}.json"
        cache = getattr(self, "_lan_creds", None)
        if cache is None:
            cache = self._lan_creds = {}
        if not refresh and serial in cache and path.exists():
            return path, cache[serial]
        data = self.run_cli(["stream", "local-sdk-keys", "--serial", serial, "--no-media-key"],
                            timeout=60, json_out=False, key_serial=serial)
        if isinstance(data, str):
            try:
                data = json.loads(data[data.index("{"):])
            except ValueError as e:
                raise BackendError("EZVIZ didn't return LAN details for this camera.") from e
        if not isinstance(data, dict):
            raise BackendError("EZVIZ didn't return LAN details for this camera.")
        ep = data.get("endpoint")
        if not isinstance(ep, dict):
            ep = data["endpoint"] = {}
        if not ep.get("host"):
            # EZVIZ sometimes leaves it out (e.g. battery cameras): use the camera's own
            # LAN IP from its device details, if EZVIZ lists one
            cam = self.cameras.get(serial)
            ip = self.cfg.cam(serial).get("rtsp_ip") or (cam.local_ip if cam else "")
            if not ip:
                raise BackendError("EZVIZ doesn't list a LAN address for this camera. Battery cameras "
                                   "usually only stream through the cloud — wake it in the EZVIZ app and try "
                                   "again, or set its IP under Advanced.")
            ep["host"] = ip
            ep.setdefault("command_port", 9010)
            ep.setdefault("stream_port", 9020)
            log(f"{serial}: EZVIZ gave no LAN address; using the camera's IP {ip}")
        path.write_text(json.dumps(data), encoding="utf-8")
        cache[serial] = data
        ep = data.get("endpoint") or {}
        log(f"{serial}: LAN details: {ep.get('host')} ports {ep.get('command_port')}/{ep.get('stream_port')}")
        return path, data

    def lan_reachable(self, serial: str, data: dict) -> bool:
        ep = data.get("endpoint") or {}
        return port_open(str(ep.get("host") or ""), int(ep.get("command_port") or 9010), 1.5)

    def lan_command(self, serial: str, creds: Path, mode: str, stream: str = "main",
                    duration: float = 0, output: str = "-", fmt: str = "mpegts") -> list[str]:
        mode, _, forced = mode.partition(":")  # "plain:main" = sub-stream requests use the main stream
        if forced:
            stream = forced
        # every LAN stream needs its own local port: the library defaults to one fixed
        # port, so a second camera streaming at the same time couldn't connect
        port = free_local_port()
        cmd = self.cli_base(json_out=False) + [
            "stream", "local-sdk-dump", "--credentials-file", str(creds),
            "--duration", str(duration), "--format", fmt, "--output", output,
            "--ffmpeg-path", ffmpeg_exe(), "--socket-timeout", "10",
            "--receiver-stream-type", "SUB" if stream == "sub" else "MAIN",
            "--receiver-port", str(port), "--receiver-ex-port", str(port),
            "--local-sdk-ecdh-receiver-port", str(port),
        ]
        return cmd + self.LAN_MODES.get(mode, [])

    def lan_env(self, serial: str) -> dict:
        env = self.cli_env(serial)
        if env.get("HOMECAM_CAM_KEY"):
            env["EZVIZ_LOCAL_MEDIA_KEY"] = env["HOMECAM_CAM_KEY"]  # decrypt with the saved code
        return env

    def lan_try(self, serial: str, creds: Path, mode: str, stream: str, seconds: int = 5) -> tuple[bool, str]:
        """Record a few seconds over LAN with one variant; (works, description)."""
        out = self._lan_dir() / f"probe_{serial}_{mode}_{stream}.ts"
        out.unlink(missing_ok=True)
        try:
            r = subprocess.run(self.lan_command(serial, creds, mode, stream, seconds, str(out)),
                               capture_output=True, text=True, errors="replace", timeout=seconds + 30,
                               env=self.lan_env(serial), creationflags=CREATE_NO_WINDOW)
            err = (r.stderr or "").strip().splitlines()
            size = out.stat().st_size if out.exists() else 0
            if size < 20_000:
                return False, f"no video ({size} bytes){': ' + err[-1][:160] if err else ''}"
            ok = video_decodes(out)
            return ok, f"{size // 1024} KB in {seconds}s, " + ("picture decodes" if ok else "picture doesn't decode")
        except subprocess.TimeoutExpired:
            return False, "timed out"
        finally:
            out.unlink(missing_ok=True)

    def lan_find_mode(self, serial: str, stream: str, encrypted: bool | None) -> str:
        """Blocking: the first LAN variant that gives a working picture (remembered)."""
        key = f"lan_mode_{stream}"
        known = str(self.cfg.cam(serial).get(key) or "")
        if known.partition(":")[0] in self.LAN_MODES:
            return known
        creds, _data = self.lan_credentials(serial)
        order = ["plain", "plain-decrypt", "ecdh", "ecdh-decrypt"]
        if encrypted:
            order = ["plain-decrypt", "ecdh-decrypt", "plain", "ecdh"]
        for mode in order:
            ok, why = self.lan_try(serial, creds, mode, stream)
            log(f"{serial}: LAN {mode} ({stream}): {why}")
            if ok:
                self.cfg.set_cam(serial, {key: mode})
                return mode
        if stream == "sub":  # some cameras only send their main stream over LAN
            main = self.lan_find_mode(serial, "main", encrypted)
            self.cfg.set_cam(serial, {key: f"{main}:main"})
            return f"{main}:main"
        raise BackendError("Couldn't get a picture over LAN with any connection type.")

    def lan_test(self, serial: str, encrypted: bool | None) -> str:
        """Blocking: a readable report for Settings → Cameras → Test LAN connection."""
        lines = []
        try:
            creds, data = self.lan_credentials(serial, refresh=True)
        except Exception as e:  # noqa: BLE001
            return f"Couldn't get LAN details from EZVIZ: {e}"
        ep = data.get("endpoint") or {}
        lines.append(f"Camera's LAN address: {ep.get('host')} (ports {ep.get('command_port') or 9010}/"
                     f"{ep.get('stream_port') or 9020})")
        if not self.lan_reachable(serial, data):
            lines.append("✗ This PC can't reach the camera on the local network. Is it on the same Wi-Fi?")
            return "\n".join(lines)
        lines.append("✓ This PC can reach the camera")
        works = []
        for stream in ("sub", "main"):
            for mode in self.LAN_MODES:
                ok, why = self.lan_try(serial, creds, mode, stream)
                lines.append(f"{'✓' if ok else '✗'} {stream} stream, {mode}: {why}")
                if ok:
                    works.append((stream, mode))
                    self.cfg.set_cam(serial, {f"lan_mode_{stream}": mode})
                    break
        lines.append("")
        lines.append("LAN view works — HomeCam will use it." if works else
                     "LAN view didn't work for this camera; HomeCam will keep using the cloud.")
        return "\n".join(lines)

    def lan_forget(self) -> None:
        """Delete the session's LAN keys (on quit)."""
        try:
            for f in self._lan_dir().glob("*"):
                f.unlink(missing_ok=True)
        except OSError:
            pass
        self._lan_creds = {}

    def cli_env(self, serial: str = "") -> dict:
        """Environment for CLI runs: hands over the saved camera code so the
        library doesn't ask EZVIZ for it (which emails you a security code)."""
        env = dict(os.environ)
        env.pop("HOMECAM_CAM_KEY", None)
        env["HOMECAM_LOW_LATENCY"] = "1" if self.cfg.get("low_latency", True) else "0"
        if serial:
            code = self.cfg.code(serial)
            if code:
                env["HOMECAM_CAM_KEY"] = code
        return env


def fetch_stream_to_mp4(url: str, dst: Path, seconds: int = 0) -> Path:
    """Save a network stream (HLS/FLV/...) to an MP4 with FFmpeg. Copies the
    streams if possible, otherwise re-encodes the video to H.264."""
    from .config import log
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    log(f"stream fetch: {parts.scheme}://{parts.netloc}/…{parts.path[-24:]}")
    ff = ffmpeg_exe()
    base = [ff, "-y", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
            "-rw_timeout", "5000000", "-i", url]
    if seconds > 0:
        base += ["-t", str(seconds)]
    tries = [
        ("copy", ["-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart"]),
        ("re-encode", ["-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                       "-c:a", "aac", "-movflags", "+faststart"]),
    ]
    last = ""
    for label, args in tries:
        r = subprocess.run(base + args + [str(dst)], capture_output=True, text=True, timeout=300,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 2048:
            log(f"stream fetch: saved {dst.stat().st_size} bytes ({label})")
            return dst
        last = (r.stderr or "").strip()[-400:]
        log(f"stream fetch ({label}) failed: {last}")
        dst.unlink(missing_ok=True)
    # describe what we got, to help diagnose
    probe = subprocess.run([ff, "-hide_banner", "-i", url], capture_output=True, text=True, timeout=60,
                           creationflags=CREATE_NO_WINDOW)
    info = [ln.strip() for ln in (probe.stderr or "").splitlines() if "Stream #" in ln or "Input #" in ln]
    log(f"stream fetch: input looks like {info[:4]}")
    raise BackendError(f"Couldn't read the recording stream: {last.splitlines()[-1] if last else 'unknown error'}")


def ffmpeg_exe() -> str:
    """FFmpeg is needed by the cloud stream proxy. imageio-ffmpeg ships one."""
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def crypto_probe(data: bytes, code: str) -> str:
    """Diagnostics for clips the library can't decrypt: find the first HEVC
    VPS/SPS and see which key derivation / cipher turns its encrypted bytes
    into a valid header. Logs only video bytes and method names, never the key."""
    import hashlib
    from Crypto.Cipher import AES
    vps = data.find(b"\x00\x00\x00\x01\x40\x01")
    sps = data.find(b"\x00\x00\x00\x01\x42\x01")
    h264 = data.find(b"\x00\x00\x00\x01\x67")
    notes = [f"vps@{vps} sps@{sps} h264sps@{h264} size={len(data)}"]
    if vps < 0:
        # maybe the NAL header is encrypted too: show the first NALs
        i = data.find(b"\x00\x00\x00\x01")
        notes.append(f"first NAL @{i}: {data[i:i + 24].hex() if i >= 0 else '-'}")
        return "; ".join(notes)
    body = data[vps + 6: vps + 6 + 32]
    notes.append(f"vps body {body.hex()}")
    cb = code.encode()
    md = hashlib.md5(cb)
    keys = {
        "code+nul16": cb.ljust(16, b"\0")[:16],
        "code+'0'16": cb.ljust(16, b"0")[:16],
        "code+nul32": cb.ljust(32, b"\0")[:32],
        "md5": md.digest(),
        "md5hex[:16]": md.hexdigest()[:16].encode(),
        "md5hex[16:]": md.hexdigest()[16:].encode(),
        "md5hex32": md.hexdigest().encode(),
        "md5(md5)": hashlib.md5(md.hexdigest().encode()).digest(),
        "sha256": hashlib.sha256(cb).digest(),
        "sha256[:16]": hashlib.sha256(cb).digest()[:16],
        "code*3": (cb * 4)[:16],
    }
    good = (b"\x0c\x01\xff\xff", b"\x0c\x01")
    hits = []
    for kname, key in keys.items():
        for mname, mk in (("ecb", lambda k: AES.new(k, AES.MODE_ECB)),
                          ("cbc-iv0", lambda k: AES.new(k, AES.MODE_CBC, iv=b"\0" * 16)),
                          ("cbc-ivkey", lambda k: AES.new(k, AES.MODE_CBC, iv=k[:16])),
                          ("ctr0", lambda k: AES.new(k, AES.MODE_CTR, nonce=b"", initial_value=0)),
                          ("cfb-iv0", lambda k: AES.new(k, AES.MODE_CFB, iv=b"\0" * 16, segment_size=128)),
                          ("ofb-iv0", lambda k: AES.new(k, AES.MODE_OFB, iv=b"\0" * 16))):
            for off in (0, 1, 2):  # how many bytes after the 2-byte header stay clear
                chunk = body[off: off + 16]
                if len(chunk) < 16:
                    continue
                try:
                    out = mk(key).decrypt(chunk)
                except Exception:
                    continue
                full = body[:off] + out
                if full.startswith(good[0]) or (full.startswith(good[1]) and full[2:4] == b"\xff\xff"):
                    hits.append(f"{kname}/{mname}/skip{off}")
    notes.append("HIT " + ", ".join(hits) if hits else "no method matched")
    return "; ".join(notes)


def free_local_port() -> int:
    """A TCP port nothing on this PC is using right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.bind(("0.0.0.0", 0))
        return sk.getsockname()[1]


def video_decodes(path: Path) -> bool:
    """True if the first few video frames actually decode (catches video that
    is still encrypted but happened to remux)."""
    ff = ffmpeg_exe()
    if not ff:
        return True
    try:
        r = subprocess.run([ff, "-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", "5",
                            "-f", "null", "-"], capture_output=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return True
    errs = r.stderr.decode(errors="ignore").count("\n")
    return r.returncode == 0 and errs < 20


def _hevc_to_h264(ff: str, path: Path) -> None:
    """H.265 clips (the battery camera) fail in Windows' media engine without
    the paid HEVC extension, so convert those to H.264, which plays everywhere.
    Short clips take a second or two. Leaves the file alone if anything fails."""
    try:
        probe = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True,
                               timeout=30, creationflags=CREATE_NO_WINDOW)
        if b"Video: hevc" not in probe.stderr:
            return
        tmp = path.with_name(path.stem + ".h264.mp4")
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
                            "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-pix_fmt", "yuv420p",
                            "-c:a", "copy", "-movflags", "+faststart", str(tmp)],
                           capture_output=True, timeout=600, creationflags=CREATE_NO_WINDOW)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1024:
            tmp.replace(path)
        else:
            tmp.unlink(missing_ok=True)
            log(f"H.264 conversion failed: {r.stderr.decode(errors='ignore')[-300:]}")
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"H.264 conversion failed: {e}")


def remux_to_mp4(src: Path, dst: Path, duration_s: int = 0) -> bool:
    """Copy the streams into an MP4 (no re-encode), with timestamps starting at
    zero and cut to the clip's own length, so the time bar shows just this clip."""
    ff = ffmpeg_exe()
    if ff and (Path(ff).exists() or shutil.which(ff)):
        cmd = [ff, "-y", "-loglevel", "error", "-fflags", "+genpts", "-i", str(src)]
        if duration_s > 0:
            cmd += ["-t", str(duration_s + 1)]
        cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac",
                "-avoid_negative_ts", "make_zero", "-reset_timestamps", "1", "-movflags", "+faststart", str(dst)]
        r = subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
            _hevc_to_h264(ff, dst)
            return True
        dst.unlink(missing_ok=True)
    try:
        import av  # type: ignore
        with av.open(str(src)) as inp, av.open(str(dst), "w", format="mp4") as out:
            mapping = {}
            for st in inp.streams:
                if st.type in ("video", "audio"):
                    try:
                        mapping[st.index] = out.add_stream_from_template(st)
                    except Exception:
                        if st.type == "video":
                            raise
            first = {}
            for pkt in inp.demux(*[inp.streams[i] for i in mapping]):
                if pkt.dts is None or pkt.pts is None:
                    continue
                idx = pkt.stream.index
                first.setdefault(idx, pkt.pts)
                if duration_s > 0 and (pkt.pts - first[idx]) * pkt.time_base > duration_s + 1:
                    continue
                pkt.stream = mapping[idx]
                out.mux(pkt)
        if dst.exists() and dst.stat().st_size > 1024:
            return True
    except Exception:
        dst.unlink(missing_ok=True)
    return False
