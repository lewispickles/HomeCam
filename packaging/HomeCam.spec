# PyInstaller recipe: builds HomeCam.exe (the app) and homecam-cli.exe (its
# hidden helper for EZVIZ streams/downloads) into one folder that shares
# Python, Qt and FFmpeg. Run via build_installer.bat.
import os
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
datas, binaries, hidden = [], [], []
for pkg in ("pyezvizapi", "imageio_ffmpeg", "keyring", "av", "ring_doorbell", "firebase_messaging",
            "aiortc", "aioice", "pylibsrtp", "google_crc32c", "pyee", "OpenSSL", "http_ece"):
    try:
        d, b, h = collect_all(pkg)
    except Exception:
        continue
    datas += d; binaries += b; hidden += h
for pkg in ("Crypto", "Cryptodome", "win32ctypes", "jaraco"):
    try:
        hidden += collect_submodules(pkg)
    except Exception:
        pass
for pkg in ("keyring", "pyezvizapi", "imageio-ffmpeg", "ring_doorbell", "firebase-messaging"):
    try:
        datas += copy_metadata(pkg)
    except Exception:
        pass
hidden += collect_submodules("homecam")
excludes = ["tkinter", "matplotlib", "IPython", "pytest",
            "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtQuick3D",
            "PySide6.Qt3DCore", "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtPdf"]


def analysis(script):
    return Analysis([os.path.join(SPECPATH, script)], pathex=[ROOT], binaries=binaries, datas=datas,
                    hiddenimports=hidden, excludes=excludes, noarchive=False)


gui = analysis("homecam_gui.py")
cli = analysis("homecam_cli.py")
icon = os.path.join(SPECPATH, "HomeCam.ico")
version = os.path.join(SPECPATH, "version_info.txt")

gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True, name="HomeCam",
              console=False, icon=icon, version=version, upx=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True, name="homecam-cli",
              console=True, icon=icon, upx=False)
COLLECT(gui_exe, gui.binaries, gui.datas, cli_exe, cli.binaries, cli.datas,
        name="HomeCam", upx=False)
