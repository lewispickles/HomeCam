"""Runs the pyezvizapi command-line tool, but answers its "camera encryption
key" lookups with the code saved in HomeCam (passed in HOMECAM_CAM_KEY).

Without this, every cloud stream / CloudPlay download asks the EZVIZ cloud for
the key, and EZVIZ emails you a "device encryption security code" each time.
Run as a script: python ezcli.py <pyezvizapi arguments>"""
import os
import subprocess
import sys

if sys.platform.startswith("win"):
    # the library starts ffmpeg.exe; without this each one pops up a terminal window
    _Popen_init = subprocess.Popen.__init__

    def _quiet_init(self, *args, **kwargs):
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x08000000  # CREATE_NO_WINDOW
        _Popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _quiet_init

from pyezvizapi.client import EzvizClient

_original = EzvizClient.get_cam_key


def _get_cam_key(self, serial, smscode=None, max_retries=0):
    key = os.environ.get("HOMECAM_CAM_KEY")
    if key and smscode is None:
        return key
    return _original(self, serial, smscode, max_retries)


EzvizClient.get_cam_key = _get_cam_key

# When HomeCam already knows the exact clip (from its own paged list), hand it
# straight to the downloader instead of searching only the newest clips.
_original_get_cloud_videos = EzvizClient.get_cloud_videos


def _get_cloud_videos(self, *args, **kwargs):
    raw = os.environ.get("HOMECAM_CLIP_JSON")
    if raw:
        import json
        try:
            return {"meta": {"code": 200}, "videos": [json.loads(raw)]}
        except ValueError:
            pass
    return _original_get_cloud_videos(self, *args, **kwargs)


EzvizClient.get_cloud_videos = _get_cloud_videos

_original_details = EzvizClient.get_cloud_video_details


def _get_cloud_video_details(self, *args, **kwargs):
    """For a clip HomeCam built from an event, keep HomeCam's time window
    (EZVIZ's details would otherwise reset it to the template clip's)."""
    res = _original_details(self, *args, **kwargs)
    raw = os.environ.get("HOMECAM_CLIP_JSON")
    if raw:
        import json
        try:
            mine = json.loads(raw)
        except ValueError:
            return res
        if mine.get("_homecam_synthetic") and isinstance(res, dict) and res.get("videos"):
            v = dict(res["videos"][0])
            for k in ("startTime", "stopTime", "videoLong"):
                v[k] = mine[k]
            v.pop("coverPic", None)
            v.pop("fileSize", None)
            res = dict(res)
            res["videos"] = [v]
    return res


EzvizClient.get_cloud_video_details = _get_cloud_video_details


def _install_tolerant_replay() -> None:
    """CloudPlay downloads. The library only reads, so when EZVIZ's server pauses
    to wait for a keep-alive ping it stalls until a 20-30 s timeout. This version
    keeps pinging while it waits, stops as soon as the whole clip has arrived,
    and keeps what it received if the server goes quiet for good."""
    import socket
    import ssl
    import time

    from pyezvizapi.exceptions import PyEzvizError
    from pyezvizapi.streaming.cloud import protocol as p

    def parse(buf: bytes):
        """One complete message from buf -> (message, rest), or None if incomplete."""
        i = buf.find(p.XML_PREFIX)
        if i < 0:
            return None
        buf = buf[i:]
        m = p._XML_END_RE.search(buf)
        if m is None:
            return None
        xml_end = m.end()
        body_end = xml_end + 2
        xml = buf[:xml_end]
        length = p._cloud_xml_int(xml, b"Length")
        n = length or 0
        if len(buf) < body_end + n + 32:
            return None
        data = buf[body_end:body_end + n]
        body = buf[:body_end + n]
        digest = buf[body_end + n:body_end + n + 32]
        msg = p._CloudReplayMessage(
            xml=xml, data=data, md5_ok=p._ezviz_md5_hex(body).encode() == digest,
            result=p._cloud_xml_int(xml, b"Result"),
            err_code=p._cloud_xml_attr_int(xml, b"Type", b"ErrCode"),
            data_type=p._cloud_xml_int(xml, b"Type"))
        return msg, buf[body_end + n + 32:]

    def download(*, stream_url, ticket, serial, channel, seq_id, begin_cas, end_cas,
                 storage_version=2, video_type=2, file_size=None, timeout=30.0):
        if not file_size:
            try:
                file_size = int(os.environ.get("HOMECAM_CLIP_BYTES") or 0) or None
            except ValueError:
                file_size = None
        host, port = p._parse_cloud_replay_stream_url(stream_url)
        xml = p._build_cloud_replay_open_xml(
            ticket=ticket, serial=serial, channel=channel, seq_id=seq_id, begin_cas=begin_cas,
            end_cas=end_cas, storage_version=storage_version, video_type=video_type)
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        out, buf, seq = bytearray(), b"", 1
        start = last_data = last_beat = time.monotonic()
        last_report = 0.0
        with socket.create_connection((host, port), timeout=timeout) as raw, \
                ctx.wrap_socket(raw, server_hostname=host) as tls:
            tls.sendall(p._cloud_replay_frame(xml, sequence=seq, command=p.CLOUD_REPLAY_OPEN_CMD))
            seq += 1
            tls.settimeout(1.0)

            def beat():
                nonlocal seq, last_beat
                tls.sendall(p._cloud_replay_frame(p._cloud_replay_heartbeat_xml(), sequence=seq,
                                                  command=p.CLOUD_REPLAY_HEARTBEAT_CMD))
                seq += 1
                last_beat = time.monotonic()

            def finish(reason):
                took = time.monotonic() - start
                sys.stderr.write(f"HOMECAM: clip {reason}: {len(out)}"
                                 f"{f'/{file_size}' if file_size else ''} bytes in {took:.1f}s\n")
                return bytes(out[:file_size] if file_size else out)

            while True:
                parsed = parse(buf)
                if parsed is not None:
                    msg, buf = parsed
                    if not msg.md5_ok:
                        raise PyEzvizError("Cloud replay packet failed MD5 validation")
                    if msg.result not in (None, 0):
                        raise PyEzvizError(f"Cloud replay returned error result {msg.result}")
                    if msg.err_code not in (None, 0):
                        raise PyEzvizError(f"Cloud replay returned packet error {msg.err_code}")
                    if msg.data_type in (0, 1, 2) and msg.data:
                        out.extend(msg.data)
                        last_data = time.monotonic()
                        if last_data - last_report >= 0.25:
                            last_report = last_data
                            # EZVIZ's fileSize overstates what it sends (usually ~70-85%),
                            # so measure progress against a realistic figure
                            expect = int(file_size * 0.8) if file_size else 0
                            sys.stderr.write(f"HOMECAM_PROGRESS {len(out)} {expect}\n")
                            sys.stderr.flush()
                        if file_size and len(out) >= file_size:
                            return finish("complete")
                    elif msg.data_type == 100:
                        return finish("ended")
                    continue
                now = time.monotonic()
                if now - last_beat >= 2:
                    beat()
                quiet = now - last_data
                # EZVIZ just stops when the clip is done (no end message). Once
                # most of the clip is here, a short silence means it's finished.
                nearly = bool(file_size) and len(out) >= file_size * 0.6
                if out and quiet > (2.5 if nearly else 8):
                    return finish("server went quiet")
                if not out and now - start > max(timeout, 20):
                    raise PyEzvizError("EZVIZ didn't send any video for this clip (timed out)")
                try:
                    chunk = tls.recv(65536)
                except (TimeoutError, socket.timeout):
                    continue
                if not chunk:
                    if out:
                        return finish("connection closed")
                    raise PyEzvizError("Cloud replay connection closed before any video arrived")
                buf += chunk

    import pyezvizapi.cli.main as cli_main
    cli_main.download_ezviz_cloud_replay = download


def _install_low_latency_remux() -> None:
    """The cloud proxy pipes video through FFmpeg, which by default studies ~5 s
    of input before passing anything on. Tell it to start straight away."""
    from pyezvizapi.streaming.media import remux

    original = remux.ffmpeg_mpegts_command

    def low_latency(*args, **kwargs):
        cmd = list(original(*args, **kwargs))
        try:
            i = cmd.index("-f")  # first -f is the input format
        except ValueError:
            return cmd
        cmd[i:i] = ["-fflags", "+nobuffer+genpts", "-flags", "low_delay",
                    "-probesize", "262144", "-analyzeduration", "1000000"]
        out = len(cmd) - 1  # before the trailing "pipe:1"
        cmd[out:out] = ["-flush_packets", "1"] + ([] if "-muxdelay" in cmd else ["-muxdelay", "0"])
        return cmd

    remux.ffmpeg_mpegts_command = low_latency


if os.environ.get("HOMECAM_LOW_LATENCY", "1") == "1":
    try:
        _install_low_latency_remux()
    except Exception as _e:
        sys.stderr.write(f"HOMECAM: low-latency remux not installed: {_e}\n")

try:
    _install_tolerant_replay()
except Exception as _e:  # library changed: fall back to its own behaviour
    sys.stderr.write(f"HOMECAM: tolerant replay not installed: {_e}\n")

def run(argv: list[str]) -> int:
    from pyezvizapi.cli.main import main

    argv = list(argv)
    if argv[:1] == ["cloud_video_decrypt"] and os.environ.get("HOMECAM_CAM_KEY") and "--serial" in argv:
        # decrypt with the saved code directly (never ask EZVIZ for it)
        i = argv.index("--serial")
        argv[i:i + 2] = ["--key", os.environ["HOMECAM_CAM_KEY"]]
    return main(argv)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
