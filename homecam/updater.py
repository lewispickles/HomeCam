"""Updates from GitHub Releases.

HomeCam asks GitHub for the latest release (at most once a day, plus the
"Check for updates" button). If it's newer, it offers to install it: the
installer is downloaded, checked against the SHA-256 published with the
release, then run silently; HomeCam closes and the installer reopens it.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .config import _local_dir, log, logs_dir

# The public repository releases come from.
REPO = "lewispickles/HomeCam"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
UA = {"User-Agent": f"HomeCam/{__version__}", "Accept": "application/vnd.github+json"}


class UpdateError(Exception):
    pass


@dataclass
class Release:
    version: str
    notes: str
    page: str
    exe_url: str
    exe_name: str
    size: int
    sha256: str  # expected hash ("" until fetched from the .sha256 file)
    sha_url: str


def _ver(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - len(nums[:3]))


def is_newer(latest: str, current: str = __version__) -> bool:
    return _ver(latest) > _ver(current)


def can_install() -> bool:
    """Only the installed program updates itself (run.bat users use git/update.bat)."""
    return bool(getattr(sys, "frozen", False)) and sys.platform.startswith("win")


def latest_release(timeout: int = 15) -> Release:
    if "OWNER/" in REPO:
        raise UpdateError("Updates aren't set up for this build.")
    try:
        with urllib.request.urlopen(urllib.request.Request(API, headers=UA), timeout=timeout) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("No releases have been published yet.") from e
        raise UpdateError(f"GitHub said {e.code} {e.reason}.") from e
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"Couldn't reach GitHub ({e}).") from e
    version = str(data.get("tag_name") or "").lstrip("vV")
    exe = sha = None
    for a in data.get("assets") or []:
        name = str(a.get("name") or "")
        if name.lower().startswith("homecam-setup") and name.lower().endswith(".exe"):
            exe = a
        elif name.lower().endswith(".exe.sha256"):
            sha = a
    if not version or exe is None:
        raise UpdateError("The latest release has no installer attached.")
    digest = str(exe.get("digest") or "")
    return Release(
        version=version,
        notes=str(data.get("body") or "").strip(),
        page=str(data.get("html_url") or f"https://github.com/{REPO}/releases/latest"),
        exe_url=str(exe.get("browser_download_url")),
        exe_name=str(exe.get("name")),
        size=int(exe.get("size") or 0),
        sha256=digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else "",
        sha_url=str(sha.get("browser_download_url")) if sha else "",
    )


def _expected_hash(rel: Release) -> str:
    want = rel.sha256
    if rel.sha_url:
        try:
            with urllib.request.urlopen(urllib.request.Request(rel.sha_url, headers=UA), timeout=20) as r:
                text = r.read(4096).decode("ascii", "ignore")
            m = re.search(r"\b[0-9a-fA-F]{64}\b", text)
            if m:
                if want and m.group(0).lower() != want:
                    raise UpdateError("The release's checksums disagree — not installing it.")
                want = m.group(0).lower()
        except UpdateError:
            raise
        except Exception as e:  # noqa: BLE001
            if not want:
                raise UpdateError(f"Couldn't fetch the checksum ({e}).") from e
    if not want:
        raise UpdateError("The release has no checksum, so it can't be verified — not installing it.")
    return want


def updates_dir() -> Path:
    """Where downloaded installers wait. Not the temp folder: HomeCam empties that
    when it closes, which is exactly when the installer needs to start."""
    return _local_dir("updates")


def clean_updates(keep: str = "") -> None:
    """Remove installers from earlier updates (once they're finished with)."""
    try:
        for f in updates_dir().glob("*"):
            if f.name != keep:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def download(rel: Release, progress=None) -> Path:
    """Download the installer to the temp folder and verify it. progress(got, total)."""
    want = _expected_hash(rel)
    dst = updates_dir() / rel.exe_name
    part = dst.with_suffix(".part")
    h = hashlib.sha256()
    got = 0
    try:
        with urllib.request.urlopen(urllib.request.Request(rel.exe_url, headers={"User-Agent": UA["User-Agent"]}),
                                    timeout=30) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or rel.size or 0)
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if progress:
                    progress(got, total)
    except Exception as e:  # noqa: BLE001
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download failed ({e}).") from e
    if h.hexdigest() != want:
        part.unlink(missing_ok=True)
        raise UpdateError("The download didn't match its checksum — not installing it.")
    part.replace(dst)
    log(f"update {rel.version} downloaded and verified ({got} bytes)")
    return dst


def launch_installer(path: Path) -> None:
    """Run the installer silently into the folder HomeCam is installed in now, but only
    once this HomeCam has completely exited. Otherwise its files (and those of its
    stream helpers) are still in use, can't be replaced, and the update is only half
    done. A hidden PowerShell waits for this process to end, then starts the
    installer; the installer reopens HomeCam when it's finished."""
    import base64
    import os
    app_dir = Path(sys.executable).resolve().parent
    local = Path.home() / "AppData" / "Local"
    scope = "/CURRENTUSER" if str(app_dir).lower().startswith(str(local).lower()) else "/ALLUSERS"
    q = lambda v: str(v).replace("'", "''")  # PowerShell single-quoted string
    args = ["/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", scope, f'/DIR="{app_dir}"']
    ulog = logs_dir() / "update.log"
    script = (
        f"$log = '{q(ulog)}'\n"
        "function Note($m) { Add-Content -Path $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) }\n"
        f"$p = {os.getpid()}\n"
        "try { Wait-Process -Id $p -Timeout 60 -ErrorAction Stop } catch {}\n"
        "Start-Sleep -Milliseconds 800\n"
        f"$exe = '{q(path)}'\n"
        "if (-not (Test-Path -LiteralPath $exe)) { Note ('installer missing: ' + $exe); exit 1 }\n"
        "try {\n"
        f"  Start-Process -FilePath $exe -ArgumentList @({', '.join(repr_ps(a) for a in args)}) -ErrorAction Stop\n"
        "  Note 'installer started'\n"
        "} catch { Note ('installer failed to start: ' + $_) }\n"
    )
    log(f"update: installer will start once HomeCam has closed ({' '.join(args)})")
    try:
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                          "-WindowStyle", "Hidden", "-EncodedCommand", enc],
                         close_fds=True, creationflags=0x08000000 | 0x00000200)  # NO_WINDOW, NEW_GROUP
    except OSError as e:  # no PowerShell: start it directly (the installer closes HomeCam itself)
        log(f"update: PowerShell unavailable ({e}); starting the installer directly")
        subprocess.Popen([str(path)] + [a.replace('"', "") if a.startswith("/DIR=") else a for a in args],
                         close_fds=True, creationflags=0x00000008 | 0x00000200)


def repr_ps(value: str) -> str:
    """A PowerShell single-quoted string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def mark_checked(cfg) -> None:
    cfg.set("update_last_check", int(time.time()))


def due(cfg, hours: int = 3) -> bool:
    return time.time() - int(cfg.get("update_last_check") or 0) >= hours * 3600
