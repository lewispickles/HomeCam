"""EZVIZ Open Platform (official developer API).

Used for CloudPlay recordings older than the newest 20 that the app API lists:
we ask for a playback address for any time window, which Qt can play directly.
Needs the user's own AppKey/AppSecret from https://ieuopen.ezviz.com/console.
"""
from __future__ import annotations

import datetime as dt
import json
import time
import urllib.parse
import urllib.request

from .config import Config, log

HOSTS = ["https://open.ezvizlife.com", "https://ieuopen.ezvizlife.com", "https://isgpopen.ezvizlife.com"]


class OpenApiError(Exception):
    pass


class OpenApi:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ---- keys ---------------------------------------------------------------
    def keys(self) -> tuple[str, str]:
        return self.cfg.secret("open_app_key"), self.cfg.secret("open_app_secret")

    @property
    def configured(self) -> bool:
        k, s = self.keys()
        return bool(k and s)

    def _post(self, url: str, form: dict) -> dict:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v not in (None, "")}).encode()
        req = urllib.request.Request(url, data=data, headers={
            "Content-Type": "application/x-www-form-urlencoded", "User-Agent": "HomeCam/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def token(self, force: bool = False) -> tuple[str, str]:
        """(accessToken, areaDomain), cached until shortly before it expires."""
        cached = self.cfg.get("open_token") or {}
        if not force and cached.get("token") and cached.get("expires", 0) > time.time() * 1000 + 3600_000:
            return self.cfg.secret("open_access_token") or cached["token"], cached.get("domain") or HOSTS[0]
        key, secret = self.keys()
        if not (key and secret):
            raise OpenApiError("Add your EZVIZ developer AppKey and AppSecret in Settings → Account.")
        last = ""
        for host in HOSTS:
            try:
                res = self._post(f"{host}/api/lapp/token/get", {"appKey": key, "appSecret": secret})
            except Exception as e:  # noqa: BLE001
                last = str(e)
                continue
            code = str(res.get("code"))
            if code == "200" and res.get("data", {}).get("accessToken"):
                d = res["data"]
                domain = (d.get("areaDomain") or host).rstrip("/")
                self.cfg.set_secret("open_access_token", d["accessToken"])
                self.cfg.set("open_token", {"token": "saved", "domain": domain,
                                            "expires": int(d.get("expireTime") or (time.time() + 6 * 86400) * 1000)})
                log(f"developer API: signed in via {host}, area {domain}")
                return d["accessToken"], domain
            last = f"{code}: {res.get('msg')}"
            log(f"developer API token via {host}: {last}")
        raise OpenApiError(f"EZVIZ didn't accept the developer key ({last}).")

    # ---- playback --------------------------------------------------------------
    COMBOS = [("/api/lapp/v2/live/address/get", 4),  # FLV playback: the one EZVIZ honours
              ("/api/lapp/live/address/get", 4),
              ("/api/lapp/v2/live/address/get", 2),
              ("/api/lapp/live/address/get", 2)]

    @staticmethod
    def _looks_live(url: str) -> bool:
        low = url.lower()
        return "/openlive/" in low or ("live" in low and not any(
            x in low for x in ("openpb", "cloud", "playback", "begin=", "rec=")))

    last_start: dt.datetime | None = None

    def cloud_playback_url(self, serial: str, channel: int, start: dt.datetime, end: dt.datetime,
                           code: str = "", widen: bool = True) -> str:
        """A temporary address for CloudPlay video between start and end.
        EZVIZ only finds a recording if the window includes the moment that
        recording began, so when it says 'none in range' we start a bit earlier.
        The start actually used is left in self.last_start."""
        last = ""
        for extra in ((0, 8, 23, 53, 113) if widen else (0,)):
            s = start - dt.timedelta(seconds=extra)
            try:
                url = self._playback_url(serial, channel, s, end, code)
                self.last_start = s
                return url
            except OpenApiError as e:
                last = str(e)
                if "10001" not in last:
                    raise
        raise OpenApiError(last or "EZVIZ couldn't provide that recording.")

    def _playback_url(self, serial: str, channel: int, start: dt.datetime, end: dt.datetime,
                      code: str = "") -> str:
        combos = list(self.COMBOS)
        known = self.cfg.get("open_playback_combo")
        if known:
            combos.sort(key=lambda c: 0 if list(c) == list(known) else 1)
        last = ""
        for attempt in range(2):
            tok, domain = self.token(force=attempt == 1)
            expired = False
            for path, protocol in combos:
                form = {"accessToken": tok, "deviceSerial": serial, "channelNo": channel,
                        "protocol": protocol, "type": 3, "quality": 1, "expireTime": 3600,
                        "startTime": start.strftime("%Y-%m-%d %H:%M:%S"),
                        "stopTime": end.strftime("%Y-%m-%d %H:%M:%S"), "code": code}
                try:
                    res = self._post(domain + path, form)
                except Exception as e:  # noqa: BLE001
                    last = str(e)
                    continue
                rc = str(res.get("code"))
                url = (res.get("data") or {}).get("url") or (res.get("data") or {}).get("liveAddress")
                shape = ""
                if url:
                    pu = urllib.parse.urlsplit(url)
                    shape = f" url={pu.netloc}/…{pu.path[-40:]}"
                log(f"developer API playback {serial} {start:%H:%M:%S}-{end:%H:%M:%S} "
                    f"protocol={protocol} {path}: code={rc} msg={res.get('msg')!r}{shape}")
                if rc == "200" and url:
                    if self._looks_live(url):
                        last = "EZVIZ returned the live stream instead of the recording"
                        continue
                    if list(known or []) != [path, protocol]:
                        self.cfg.set("open_playback_combo", [path, protocol])
                    return url
                last = f"{rc}: {res.get('msg')}"
                if rc == "10001":
                    break  # no recording begins in this window — caller widens it
                if rc in ("10002",):  # token expired
                    expired = True
                    break
            if not expired:
                break
        raise OpenApiError(f"EZVIZ couldn't provide that recording ({last}).")
