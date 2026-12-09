"""`python -m homecam --diagnose` — checks each piece against your real account
and prints a report you can paste back to Claude. No passwords, codes or
tokens are printed."""
from __future__ import annotations

import datetime as dt
import getpass
import platform
import sys
import traceback

from .backend import CATEGORY_FEEDS, EzvizBackend, NeedsSmsCode, port_open
from .config import Config, token_path


def _ok(msg):
    print(f"  [OK]   {msg}")


def _bad(msg):
    print(f"  [FAIL] {msg}")


def run() -> int:
    print("HomeCam diagnostics\n===================")
    print(f"Python {sys.version.split()[0]} on {platform.platform()}")
    for mod in ("PySide6", "pyezvizapi", "av", "keyring", "PIL"):
        try:
            m = __import__(mod)
            _ok(f"{mod} {getattr(m, '__version__', '')}")
        except Exception as e:
            _bad(f"{mod}: {e}")

    cfg = Config()
    be = EzvizBackend(cfg)
    print("\nSign-in")
    try:
        if be.has_token():
            be.login()
            _ok(f"Signed in with saved session ({token_path()})")
        else:
            acct = input("  EZVIZ account (email/phone): ").strip()
            pw = getpass.getpass("  Password (hidden): ")
            try:
                be.login(acct, pw, cfg.get("region"))
            except NeedsSmsCode as e:
                code = input(f"  {e} Code: ").strip()
                be.login(acct, pw, cfg.get("region"), sms_code=code)
            _ok("Signed in")
    except Exception as e:
        _bad(f"{type(e).__name__}: {e}")
        return 1

    print("\nCameras")
    try:
        cams = be.load_cameras()
        for c in cams.values():
            code = bool(cfg.code(c.serial))
            lan = port_open(c.local_ip, c.rtsp_port) if c.local_ip else False
            print(f"  - {c.name!r} serial={c.serial} online={c.online} model={c.category!r} "
                  f"ip={c.local_ip or '-'} rtsp_port={c.rtsp_port} rtsp_reachable={lan} "
                  f"battery={c.battery} battery_cam={c.is_battery} code_saved={code}")
            keys = sorted(k for k in c.raw.keys())
            print(f"      status keys: {', '.join(keys)[:400]}")
    except Exception as e:
        _bad(f"{type(e).__name__}: {e}")
        traceback.print_exc()
        return 1

    print("\nEvents today (per feed)")
    for name, stype in CATEGORY_FEEDS:
        try:
            evs = be.fetch_events(dt.date.today(), limit=20, feeds=[(name, stype)])
            with_pic = sum(1 for e in evs if e.pic)
            _ok(f"{name:9} ({stype}): {len(evs)} events, {with_pic} with pictures")
        except Exception as e:
            _bad(f"{name:9} ({stype}): {e}")
    try:
        evs = be.fetch_events(dt.date.today(), limit=20)
        if evs:
            ev = next((e for e in evs if e.pic), evs[0])
            print(f"  newest: {ev.when} {ev.category} serial={ev.serial} pic={'yes' if ev.pic else 'no'} "
                  f"picCrypt={ev.crypt!r}")
            print(f"  row keys: {', '.join(sorted(ev.raw.keys()))[:400]}")
            if ev.pic:
                img = be.fetch_image(ev.pic, cfg.code(ev.serial))
                (_ok if img else _bad)(f"snapshot download/decrypt: {len(img) if img else 0} bytes")
    except Exception as e:
        _bad(f"events: {e}")

    print("\nCloudPlay clips")
    for c in cams.values():
        try:
            clips = be.list_cloud_clips(c.serial, 1, limit=5)
            _ok(f"{c.name}: {len(clips)} recent clip(s)" +
                (f", newest {clips[0].start} ({clips[0].duration_s}s)" if clips else ""))
            if clips:
                print(f"      clip keys: {', '.join(sorted(clips[0].raw.keys()))[:300]}")
        except Exception as e:
            _bad(f"{c.name}: {e}")

    print("\nDone. Copy everything above into the chat if something says FAIL.")
    return 0
