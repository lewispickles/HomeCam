"""Background work: a thread pool helper, the event poller and the cloud
stream proxies (used for the battery camera and when you're away from home)."""
from __future__ import annotations

import datetime as dt
import subprocess
import threading
import time
import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThread, QThreadPool, Signal, Slot

from .backend import CREATE_NO_WINDOW, EzvizBackend, port_open
from .config import Config, log, logs_dir


# ---------------------------------------------------------------- thread pool
class _Dispatcher(QObject):
    """Lives on the GUI thread; runs callbacks there (queued), so worker
    threads never touch widgets directly."""
    call = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.QueuedConnection)

    @Slot(object, object)
    def _run(self, fn, arg) -> None:
        try:
            fn(arg)
        except RuntimeError:  # widget deleted while the job ran
            pass
        except Exception as e:  # noqa: BLE001
            log_error(e)


class _Job(QRunnable):
    def __init__(self, fn, on_done, on_error, dispatcher):
        super().__init__()
        self.fn, self.on_done, self.on_error, self.dispatcher = fn, on_done, on_error, dispatcher

    @Slot()
    def run(self) -> None:
        try:
            res = self.fn()
        except Exception as e:  # noqa: BLE001
            log_error(e)
            if self.on_error:
                self.dispatcher.call.emit(self.on_error, str(e) or type(e).__name__)
            return
        if self.on_done:
            self.dispatcher.call.emit(self.on_done, res)


_pool = QThreadPool()
_pool.setMaxThreadCount(6)
_dispatcher: _Dispatcher | None = None


def run_async(fn: Callable[[], Any], on_done: Callable[[Any], None] | None = None,
              on_error: Callable[[str], None] | None = None) -> None:
    """Run fn on a worker thread; on_done/on_error are called on the GUI thread.
    Must be called from the GUI thread."""
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = _Dispatcher()
    _pool.start(_Job(fn, on_done, on_error, _dispatcher))


def log_error(e: BaseException) -> None:
    try:
        with open(logs_dir() / "homecam.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {type(e).__name__}: {e}\n")
            f.write("".join(traceback.format_exception(type(e), e, e.__traceback__))[-4000:])
    except Exception:
        pass


# ---------------------------------------------------------------- event poller
class EventPoller(QThread):
    """Polls the EZVIZ message list. The first poll only primes the 'seen' set,
    so you don't get a flood of notifications at start-up."""
    new_events = Signal(list)      # list[Event] not seen before (newest first)
    all_events = Signal(list)      # today's full list, for the timeline
    status = Signal(str)

    def __init__(self, backend: EzvizBackend, cfg: Config):
        super().__init__()
        self.backend = backend
        self.cfg = cfg
        self._wake = threading.Event()
        self._stop = False
        self._seen: set[str] = set()
        self._primed = False
        self._push_on = False

    def poke(self, *_args) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()
        self.backend.stop_push()

    def run(self) -> None:
        while not self._stop:
            self._maybe_push()
            try:
                events = self.backend.fetch_events(dt.date.today())
                fresh = [e for e in events if e.key not in self._seen]
                self._seen.update(e.key for e in events)
                self.all_events.emit(events)
                if self._primed and fresh:
                    self.new_events.emit(fresh)
                self._primed = True
                self.status.emit(f"Events updated {dt.datetime.now():%H:%M:%S}"
                                 + (" · instant push on" if self._push_on else ""))
            except Exception as e:  # noqa: BLE001
                log_error(e)
                self.status.emit(f"Couldn't fetch events: {e}")
            interval = max(10, int(self.cfg.get("poll_interval_s", 30)))
            self._wake.wait(interval)
            self._wake.clear()

    def _maybe_push(self) -> None:
        want = bool(self.cfg.get("instant_push"))
        if want and not self._push_on:
            self._push_on = self.backend.start_push(lambda *_: self._wake.set())
        elif want and self._push_on:
            self._push_on = self.backend.check_push()
        elif not want and self._push_on:
            self.backend.stop_push()
            self._push_on = False


# ---------------------------------------------------------------- cloud proxies
class CloudProxies:
    """One `pyezvizapi stream proxy` process per camera, started on demand.
    Each serves http://127.0.0.1:<port>/<serial>.ts"""
    BASE_PORT = 18558

    def __init__(self, backend: EzvizBackend):
        self.backend = backend
        self.procs: dict[str, tuple[subprocess.Popen, int]] = {}
        self.users: dict[str, int] = {}
        self.modes: dict[str, str] = {}
        self.lan: dict[str, LanRelay] = {}
        self._lock = threading.Lock()

    def _port_for(self, serial: str) -> int:
        used = {p for _, p in self.procs.values()}
        port = self.BASE_PORT
        while port in used or port_open("127.0.0.1", port, 0.1):
            port += 1
        return port

    def acquire(self, serial: str, channel: int = 1, decode: str = "auto", wait_s: float = 25) -> str:
        """Blocking: start (or reuse) the proxy and return its URL."""
        with self._lock:
            self.users[serial] = self.users.get(serial, 0) + 1
            entry = self.procs.get(serial)
            if entry and entry[0].poll() is None and self.modes.get(serial) == decode:
                proc, port = entry
            else:
                if entry:
                    _kill(entry[0])
                port = self._port_for(serial)
                self.modes[serial] = decode
                logf = open(logs_dir() / f"proxy_{serial}.log", "a", encoding="utf-8")
                logf.write(f"--- starting proxy, decode={decode}\n")
                logf.flush()
                proc = subprocess.Popen(self.backend.proxy_command(serial, channel, port, decode),
                                        stdout=logf, stderr=subprocess.STDOUT,
                                        creationflags=CREATE_NO_WINDOW,
                                        env=self.backend.cli_env(serial))
                self.procs[serial] = (proc, port)
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if proc.poll() is not None:
                tail = ""
                try:
                    tail = (logs_dir() / f"proxy_{serial}.log").read_text(encoding="utf-8")[-300:]
                except Exception:
                    pass
                self.release(serial)
                raise RuntimeError(f"Cloud stream stopped: {tail.strip() or 'no output'}")
            if port_open("127.0.0.1", port, 0.3):
                log(f"cloud proxy ready for {serial} on port {port}")
                return f"http://127.0.0.1:{port}/{serial}.ts"
            time.sleep(0.4)
        self.release(serial)
        raise RuntimeError("Timed out waiting for the cloud stream.")

    def acquire_lan(self, serial: str, cmd: list[str], env: dict) -> str:
        """Start a LAN relay for this camera (one viewer at a time) and return its URL."""
        with self._lock:
            old = self.lan.pop(serial, None)
        if old is not None:
            old.stop()
        relay = LanRelay(serial, cmd, env)
        url = relay.start()
        with self._lock:
            self.lan[serial] = relay
            self.users[serial] = self.users.get(serial, 0) + 1
        return url

    def lan_failed(self, serial: str) -> bool:
        r = self.lan.get(serial)
        return bool(r and r.failed.is_set())

    def release(self, serial: str) -> None:
        with self._lock:
            n = self.users.get(serial, 0) - 1
            self.users[serial] = max(0, n)
            if n <= 0:
                entry = self.procs.pop(serial, None)
                if entry:
                    _kill(entry[0])
                relay = self.lan.pop(serial, None)
                if relay is not None:
                    relay.stop()

    def force_release(self, serial: str) -> None:
        with self._lock:
            self.users[serial] = 0
            entry = self.procs.pop(serial, None)
            if entry:
                _kill(entry[0])
            relay = self.lan.pop(serial, None)
        if relay is not None:
            relay.stop()

    def stop_all(self) -> None:
        with self._lock:
            for proc, _ in self.procs.values():
                _kill(proc)
            self.procs.clear()
            self.users.clear()
            relays = list(self.lan.values())
            self.lan.clear()
        for r in relays:
            r.stop()
        try:
            self.backend.lan_forget()
        except Exception:
            pass


class LanRelay:
    """Serves one camera's direct LAN stream (EZVIZ-app style) to the player:
    http://127.0.0.1:<port>/live.ts. Each player connection starts
    `stream local-sdk-dump --output -` and copies its MPEG-TS to the player;
    HomeCam owns that process and stops it when the player goes."""

    def __init__(self, serial: str, cmd: list[str], env: dict):
        self.serial, self.cmd, self.env = serial, cmd, env
        self.proc: subprocess.Popen | None = None
        self.server = None
        self.port = 0
        self.failed = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> str:
        import http.server
        import socketserver
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_GET(self):
                relay._serve(self)

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.port}/live.ts"

    def _serve(self, handler) -> None:
        import os as _os
        with self._lock:
            self._kill_proc()
            logf = open(logs_dir() / f"lan_{self.serial}.log", "a", encoding="utf-8")
            logf.write(f"--- {dt.datetime.now():%H:%M:%S} starting LAN stream\n")
            logf.flush()
            self.proc = proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=logf,
                                                env=self.env, creationflags=CREATE_NO_WINDOW)
        got = 0
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp2t")
            handler.send_header("Cache-Control", "no-cache")
            handler.end_headers()
            fd = proc.stdout.fileno()
            while True:
                chunk = _os.read(fd, 65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                got += len(chunk)
        except (OSError, ValueError):
            pass  # the player went away
        finally:
            if got == 0:
                self.failed.set()
            with self._lock:
                if self.proc is proc:
                    self._kill_proc()

    def _kill_proc(self) -> None:
        if self.proc is not None:
            _kill(self.proc)
            self.proc = None

    def stop(self) -> None:
        with self._lock:
            self._kill_proc()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None


def _playable(path) -> bool:
    """True if FFmpeg can read the file's video to the end (the MP4 index was written)."""
    from .backend import ffmpeg_exe
    try:
        r = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=60, creationflags=CREATE_NO_WINDOW)
        return "moov atom not found" not in (r.stderr or "") and "Invalid data found" not in (r.stderr or "")[:200]
    except Exception:
        return False


def probe_stream(url: str, need: int = 64 * 1024, timeout: float = 20) -> tuple[bool, str]:
    """Read the start of a proxy stream. (True, '') if media flows; otherwise
    (False, reason). An encrypted stream without decryption gives HTTP 502."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            got = 0
            deadline = time.time() + timeout
            while got < need and time.time() < deadline:
                chunk = r.read(8192)
                if not chunk:
                    break
                got += len(chunk)
            return (got >= need, f"only {got} bytes")
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.reason}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(3)
        except Exception:
            proc.kill()


# ---------------------------------------------------------------- recording relay
class StreamRelay:
    """Turns an EZVIZ recording stream (FLV/HLS) into something Qt plays well
    (MPEG-TS over a local HTTP address), saving an MP4 copy at the same time —
    one EZVIZ stream, playback starts within a couple of seconds."""

    def __init__(self, source_url: str, save_path, seconds: int):
        self.source_url = source_url
        self.save_path = save_path
        self.seconds = seconds
        self.server = None
        self.done = threading.Event()
        self.saved = False
        self.error = ""
        self._served = False

    def start(self) -> str:
        import http.server

        from .backend import ffmpeg_exe
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_GET(self):  # noqa: N802
                self.connection.settimeout(4)  # if the player stops reading, don't hold up the copy
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                first = not relay._served and relay.save_path is not None
                relay._served = True
                part = relay.save_path.with_suffix(".part.mp4") if relay.save_path else None
                # EZVIZ recordings often end with a damaged frame: drop broken data instead of stopping
                cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                       "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
                       "-rw_timeout", "5000000", "-i", relay.source_url]
                if relay.seconds > 0:
                    cmd += ["-t", str(relay.seconds)]
                cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac"]
                if first:
                    target = str(part).replace("\\", "/")
                    # onfail=ignore: if the copy can't be written, keep the stream playing
                    # either side may fail on its own without stopping the other
                    cmd += ["-f", "tee", f"[f=mpegts:onfail=ignore]pipe:1|"
                                         f"[f=mp4:movflags=+faststart:onfail=ignore]{target}"]
                else:
                    cmd += ["-f", "mpegts", "pipe:1"]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        creationflags=CREATE_NO_WINDOW)
                try:
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError, OSError, TimeoutError):
                            # viewer moved on: keep saving to the file in the background
                            proc.stdout.read()
                            break
                    proc.wait(timeout=600)
                finally:
                    err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                    if relay.save_path is None:
                        relay.done.set()
                    elif first:
                        if part.exists() and part.stat().st_size > 2048 and _playable(part):
                            part.replace(relay.save_path)
                            relay.saved = True
                            log(f"recording relay: saved {relay.save_path.name}")
                        else:
                            relay.error = err[-300:] or f"ffmpeg exited {proc.returncode}"
                            log(f"recording relay failed: {relay.error}")
                            part.unlink(missing_ok=True)
                        relay.done.set()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/recording.ts"

    def wait(self, timeout: float = 900) -> bool:
        self.done.wait(timeout)
        return self.saved

    def stop(self) -> None:
        if self.server:
            threading.Thread(target=self.server.shutdown, daemon=True).start()
