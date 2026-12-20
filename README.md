<p align="center">
  <img src=".github/readme/banner.png" alt="HomeCam: live view, picture-in-picture, events, CloudPlay and notifications for EZVIZ cameras" width="100%">
</p>

<h3 align="center">A lighter, faster replacement for EZVIZ Studio on Windows.</h3>

<p align="center">
  <a href="https://github.com/lewispickles/HomeCam/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/lewispickles/HomeCam?style=for-the-badge&label=release&color=5b8cff"></a>
  <a href="https://github.com/lewispickles/HomeCam/actions/workflows/release.yml"><img alt="Build" src="https://img.shields.io/github/actions/workflow/status/lewispickles/HomeCam/release.yml?style=for-the-badge&label=build"></a>
  <img alt="Windows 10 and 11" src="https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?style=for-the-badge&logo=windows&logoColor=white">
  <img alt="Python 3.13" src="https://img.shields.io/badge/Python-3.13-3776AB?style=for-the-badge&logo=python&logoColor=white">
  <img alt="Qt 6 (PySide6)" src="https://img.shields.io/badge/Qt%206-PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white">
  <img alt="FFmpeg" src="https://img.shields.io/badge/FFmpeg-video-007808?style=for-the-badge&logo=ffmpeg&logoColor=white">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-8c93a0?style=for-the-badge"></a>
</p>

<p align="center">
  <a href="https://github.com/lewispickles/HomeCam/releases/latest"><img alt="Download for Windows" src="https://img.shields.io/badge/Download%20for%20Windows-HomeCam--Setup.exe-5b8cff?style=for-the-badge&logo=windows&logoColor=white"></a>
</p>

HomeCam shows your EZVIZ cameras in a clean, modern window that works properly with Windows: Snap Layouts, multiple monitors, the system tray and notifications you control. It uses a fraction of the resources of EZVIZ Studio, prefers your home network for live view, and keeps itself up to date.

## What it does

| | Feature | What you get |
|---|---|---|
| 📺 | **Live view** | A camera grid that resizes cleanly. At home it connects straight to the cameras over Wi-Fi, the same way the EZVIZ app's LAN option does, with no setup. Away from home it uses the EZVIZ cloud. Low-latency mode cuts the usual delay. |
| 🪟 | **Own windows & picture-in-picture** | Pop any camera into its own full-quality window that works with Snap Layouts, Win+Arrow and FancyZones. It can stretch to fill widescreen monitors, or go full screen. Or use the always-on-top PiP: drag it to any monitor, resize it from any edge, and switch cameras from its drop-down. Cameras you switch away from keep running, so switching back is instant. |
| 🔔 | **Events** | A timeline of detections with snapshots. Filter by day, camera and type (person, vehicle, motion, sound, doorbell). Click an event to jump straight to its recording. |
| ☁️ | **CloudPlay** | Browse, stream and save your cloud recordings, with a progress bar, seeking and 0.5×–8× playback. It decrypts encrypted cameras' clips, including H.265 battery cameras. Clips are only kept if you press **Save**. |
| 🕰️ | **Older recordings** | With a free EZVIZ developer key, open recordings beyond the newest 20 that EZVIZ normally lists. |
| 📣 | **Notifications your way** | Choose which cameras and event types alert you, with a minimum gap between alerts and quiet hours. The doorbell can still get through during quiet hours. Snooze for an hour. Alerts can be a pop-up with the snapshot, a Windows notification, or both. |
| 🛎️ | **Ring doorbell** | Sign in to Ring and the doorbell becomes a camera: watch it live in the grid, its own window or the PiP. Presses and motion appear in Events, alerts pop up within seconds with a snapshot, a ding-dong plays on your PC, and recordings play in HomeCam (with Ring Protect). |
| 🛡️ | **Security mode** | Switch Home / Away from the sidebar or the tray. |
| 🔄 | **Automatic updates** | Checks for new versions when it starts and every few hours, verifies the download against its published checksum, then updates and reopens itself. |
| 🪶 | **Light on resources** | Streams pause while minimised or on another page. Battery cameras wake only when you look at them and sleep again afterwards. It lives quietly in the tray. |

## Supported cameras

Tested with these models. Other EZVIZ Wi-Fi cameras should work too.

| Camera | Live view | Notes |
|---|---|---|
| C3N, C3W | 🏠 LAN or ☁️ cloud | LAN like the EZVIZ app, no setup: see [below](#lan-view-at-home) |
| C6N | 🏠 Local or ☁️ cloud | Switches to the cloud by itself when you're away from home |
| BC1C (battery) | ☁️ Cloud | Wakes on demand; encrypted H.265 clips are decrypted and converted to H.264 for playback |

## Getting started

1. **Download** `HomeCam-Setup-x.y.z.exe` from the [latest release](https://github.com/lewispickles/HomeCam/releases/latest) and run it. It installs just for you, so it doesn't need admin rights. Python doesn't need to be installed.
2. **Sign in.** HomeCam opens on **Settings → Account**. Enter your EZVIZ email and password, choose your region and press **Sign in**. If EZVIZ sends you a code, HomeCam asks for it.
3. **Add camera codes.** In **Settings → Cameras**, type each camera's **verification code**: the 6 capital letters on its sticker, usually under the QR code. HomeCam needs it to decrypt snapshots and clips and to use fast local view.
4. Optional: **older recordings.** To browse CloudPlay beyond the newest 20 clips, create a free key at the [EZVIZ Open Platform](https://open.ezvizlife.com/) and add the AppKey and AppSecret in **Settings → Account**.

### LAN view at home

On your home Wi-Fi, HomeCam connects straight to each camera, just like choosing **LAN** in the EZVIZ app:
1. it asks EZVIZ for the camera's LAN address and a short-lived local key;
2. it streams directly from the camera, using the camera's own protocol (ports 9010/9020);
3. it decrypts the video locally with your saved camera code;
4. it decodes and shows each frame the moment it arrives, with no buffering, so LAN view is near-instant.

There's nothing to switch on. To check a camera, use **Settings → Cameras → Test LAN connection**.

If you've also switched on RTSP for a camera in the EZVIZ app, HomeCam uses that first. Away from home, everything goes through the cloud.

## Privacy & security

- **Your password is never stored.** HomeCam keeps only EZVIZ's session token, in `%APPDATA%\HomeCam`.
- **Camera codes and developer keys** are stored in Windows Credential Manager, not in files.
- **Clips are decrypted on your PC** with your camera code. HomeCam never asks EZVIZ for your camera's key, which would trigger "device encryption code" emails.
- **Nothing goes anywhere except EZVIZ** and GitHub, which is only used to check for updates.
- Updates are only installed if they match the SHA-256 checksum published with the release.

## Troubleshooting

| Problem | Try this |
|---|---|
| A camera won't start | Turn off **Settings → App → Low-latency live view**, or pick another decode option from the camera's ⋯ menu |
| Live view says "cloud" at home | Use **Settings → Cameras → Test LAN connection** and check the PC is on the same Wi-Fi as the camera |
| "No CloudPlay clip found" for an old event | Add an EZVIZ developer key to reach recordings beyond the newest 20 |
| Anything else | Logs are in `%LOCALAPPDATA%\HomeCam\logs`. They contain camera serials and IP addresses, so check them before sharing publicly. |

> HomeCam is an independent project. It isn't made, endorsed or supported by EZVIZ or Ring. It uses the open-source [pyezvizapi](https://pypi.org/project/pyezvizapi/) library, which also powers Home Assistant's EZVIZ integration. If EZVIZ changes their servers, something may break until the library catches up.

## For developers

<details>
<summary><b>Contents</b>: repository layout, running from source, building and releasing</summary>

### Repository layout

```
homecam/
  app.py          main window, tray, sidebar and updates UI
  live.py         live grid, camera tiles, pop-out windows
  pip.py          picture-in-picture windows
  events.py       events timeline and snapshot cache
  clips.py        CloudPlay browser, player, progress and saving
  notify.py       notification rules and pop-ups
  settings.py     settings pages
  backend.py      EZVIZ account, cameras, events and clip downloads
  openapi.py      EZVIZ Open Platform (developer key) playback
  psdecrypt.py    decrypts encrypted MPEG-PS video (cloud clips)
  ezcli.py        runs the pyezvizapi CLI with HomeCam's patches
  workers.py      background jobs, stream proxies and relays
  updater.py      GitHub Releases update check and installer
  config.py       settings, paths and Credential Manager storage
  theme.py        colours, icons and widgets
packaging/
  HomeCam.spec    PyInstaller recipe (HomeCam.exe + homecam-cli.exe)
  HomeCam.iss     Inno Setup installer script
  constraints.txt pinned library versions for release builds
.github/workflows/release.yml   builds and publishes the installer
```

### Running from source

Requires Windows 10/11 and Python 3.12 or newer.

```bat
install.bat         :: creates .venv and installs requirements
run.bat             :: starts HomeCam
diagnose.bat        :: tests sign-in, cameras, events, snapshots and CloudPlay
```

When run from source, logs, temp files and saved clips live in the project folder.

### Building the installer locally

```bat
build_installer.bat :: PyInstaller + Inno Setup → dist\HomeCam-Setup-x.y.z.exe
```

### Releasing a new version

Open **Actions → Release → Run workflow** and enter the version (for example `1.2.0`), or push a tag such as `v1.2.0`. GitHub Actions builds the installer on Windows and checks that the packaged helper starts. It then publishes a release with the installer and a `.sha256` checksum. Installed copies pick it up within a day. For your own release notes, add `release-notes/1.2.0.md` before running it.

Library versions for release builds are pinned in `packaging/constraints.txt`. HomeCam patches parts of pyezvizapi, so test upgrades locally first.

### Roadmap

- ✅ Live grid, own windows, picture-in-picture with a camera switcher
- ✅ Events timeline with snapshots and custom notifications
- ✅ CloudPlay playback, seeking, saving and download progress
- ✅ Older recordings through the EZVIZ developer API
- ✅ Decryption of encrypted cloud clips (H.265 battery cameras)
- ✅ Windows installer and automatic updates
- ✅ LAN view like the EZVIZ app, no RTSP setup
- ✅ Ring doorbell: events, instant alerts, ding-dong, snapshots and recordings
- ✅ Ring doorbell live view
- ⬜ Developer API usage counter and daily safety cap
- ⬜ Automatic clean-up of old saved clips
- ⬜ Lower-quality option for developer API playback

</details>

## Licence

HomeCam is open source under the [MIT licence](LICENSE): you're free to use, change and share it. It comes with no warranty. Bundled components keep their own licences: Qt/PySide6 (LGPL), FFmpeg (LGPL/GPL), pyezvizapi (Apache 2.0) and python-ring-doorbell (LGPL) and aiortc (BSD).
