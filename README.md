# HomeCam: a lighter replacement for EZVIZ Studio

HomeCam is a small Windows app for your EZVIZ cameras (C3N, C3W, C6N and the BC1C battery camera). It can:

- **Show live view** in a grid that resizes cleanly. Double-click a camera, or press ⧉, to open it in its own window. That window works with Windows Snap Layouts, Win+Arrow keys, FancyZones and so on. F11 makes it full-screen. Pop-outs reopen where you left them.
- **Show events.** You get a timeline of detections with snapshots. You can filter by day, camera and type (person, vehicle, motion, sound, doorbell). The **Find CloudPlay clip** button jumps to the matching cloud recording.
- **Play CloudPlay clips.** It lists, downloads, decrypts and plays your cloud recordings. You can play at 0.5× to 8× speed and save them as MP4.
- **Send notifications you control.** You choose which cameras and which event types notify you, and the minimum gap between alerts. You can set quiet hours, and still let the doorbell through during them. You can snooze for an hour. The alert can be a pop-up with the snapshot, a normal Windows notification, or both.
- **Use few resources.** The grid uses each camera's light sub-stream. Streams stop when the window is minimised or you're on another page. The battery camera only wakes when you click it, and turns off again after 2 minutes. Closing the window keeps HomeCam in the tray so notifications still arrive.

## Install

1. Download **HomeCam-Setup-x.y.z.exe** from the [latest release](../../releases/latest) and run it. It installs just for you, so it doesn't need admin rights. Python doesn't need to be installed.
2. HomeCam opens on **Settings → Account**. Enter your EZVIZ email and password and choose your region, then press **Sign in**. If EZVIZ texts or emails you a code, HomeCam asks for it. Your password is never saved, only a session token in `%APPDATA%\HomeCam`.
3. Go to **Settings → Cameras**. For each camera, type the **verification code** from its sticker: 6 capital letters, usually under the QR code. HomeCam needs it to decrypt snapshots and clips and to use fast local view. It's stored in Windows Credential Manager, never in a file.

### Updates

HomeCam checks this repository's releases once a day. If there's a newer version, it offers to install it: it downloads the installer, checks it against the published SHA-256 checksum, then updates and reopens. You can also use **Settings → App → Check for updates**.

### Publishing a new version (maintainers)

Push a tag such as `v1.2.0`, or run the **Release** workflow by hand. GitHub Actions builds the installer on Windows and publishes it as a release, with a `.sha256` file alongside. To use your own release notes, add `release-notes/1.2.0.md`. Library versions are pinned in `packaging/constraints.txt`.

### Running from source

Install Python 3.12+, run `install.bat`, then `run.bat`. `build_installer.bat` builds the installer locally and needs Inno Setup.

### Faster local live view (recommended for C3N, C3W and C6N)

By default, live view goes through EZVIZ's cloud. To have the cameras stream directly over your home Wi-Fi, turn on RTSP once for each camera in the **EZVIZ phone app**:

**Profile → Settings → LAN Live View → Start Scanning → tap the camera → ⚙ (top right) → Local Server Settings → Enable RTSP**

With *Live view via: Automatic*, HomeCam uses the local stream when the camera is reachable at home. When it isn't, for example the C6N while you're on holiday, it switches to the cloud by itself. The BC1C battery camera has no RTSP, so it always uses the cloud.

## If something doesn't work

When running from source, double-click **`diagnose.bat`**. It tests each part against your account: sign-in, cameras, events, snapshots and CloudPlay. It prints a report with no passwords or codes in it. Paste that report back to Claude.

Errors are also written to `%LOCALAPPDATA%\HomeCam\logs\homecam.log` (or the `logs` folder when running from source). Logs contain camera serials and IP addresses, so check them before posting them anywhere public.

`update.bat` updates the EZVIZ library. EZVIZ sometimes changes their servers and the library's authors keep up with it, so run this if things suddenly stop working.

## Good to know

- HomeCam uses **pyezvizapi**, the unofficial open-source library behind Home Assistant's EZVIZ integration. It isn't made or supported by EZVIZ, so an EZVIZ server change can break something until the library catches up.
- Each live view and notification uses your normal EZVIZ account, like the phone app does. Nothing goes anywhere except EZVIZ.
- Settings: **App** lets HomeCam start with Windows, start minimised to the tray, change how often it checks for events, and more.
