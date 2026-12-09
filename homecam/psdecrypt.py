"""Decrypts EZVIZ/Hikvision encrypted MPEG-PS video (CloudPlay clips).

The camera encrypts the start of every video NAL unit: after the start code and
the codec's NAL header (2 bytes for H.265, 1 for H.264), up to 4096 bytes are
AES-128-ECB encrypted in whole 16-byte blocks with the camera's verification
code (zero-padded to 16 bytes). The MPEG-PS and PES framing stays clear.

pyezvizapi implements the same scheme, but its packet scanner skips the PES
layout used by some cloud recordings (seen with the BC1C battery camera), so
the video came out still encrypted. This works on the video elementary stream
across PES packet boundaries instead.
"""
from __future__ import annotations

PREFIX = 4096
BLOCK = 16


def _video_payload_ranges(data: bytes) -> list[tuple[int, int]]:
    """(start, end) of every video PES payload, in file order."""
    out: list[tuple[int, int]] = []
    n = len(data)
    i = data.find(b"\x00\x00\x01")
    while 0 <= i and i + 4 <= n:
        sid = data[i + 3]
        if sid == 0xBA:  # pack header
            if i + 14 > n:
                break
            if data[i + 4] >> 6 == 1:  # MPEG-2
                step = 14 + (data[i + 13] & 0x07)
            else:  # MPEG-1
                step = 12
            i += step
        elif sid == 0xB9:  # end code
            i += 4
        elif sid >= 0xBB:  # anything with a length field
            if i + 6 > n:
                break
            length = int.from_bytes(data[i + 4:i + 6], "big")
            end = i + 6 + length
            if 0xE0 <= sid <= 0xEF and length:
                if i + 9 <= n:
                    start = i + 9 + data[i + 8]
                    if start <= min(end, n):
                        out.append((start, min(end, n)))
            if length == 0:  # unbounded: runs to the next pack/PES start
                nxt = data.find(b"\x00\x00\x01", i + 6)
                end = nxt if nxt > 0 else n
                if 0xE0 <= sid <= 0xEF and i + 9 <= n:
                    out.append((i + 9 + data[i + 8], end))
            i = end
            if i < n and data[i:i + 3] != b"\x00\x00\x01":  # lost sync: resync
                i = data.find(b"\x00\x00\x01", i)
            continue
        else:  # not a PS start code: resync
            i = data.find(b"\x00\x00\x01", i + 1)
            continue
        if i < n and data[i:i + 3] != b"\x00\x00\x01":
            i = data.find(b"\x00\x00\x01", i)
    return out


def _plausible_header(b: bytes, header: int) -> bool:
    if header == 2:  # HEVC: forbidden bit 0, layer id 0, temporal id 1
        return len(b) >= 2 and b[0] & 0x81 == 0 and b[1] == 0x01
    return len(b) >= 1 and b[0] & 0x80 == 0 and 1 <= (b[0] & 0x1F) <= 23  # H.264


def detect_header_size(data: bytes) -> int:
    """2 for H.265, 1 for H.264 (by which parameter-set NAL shows up first)."""
    hevc = data.find(b"\x00\x00\x01\x40\x01")
    h264 = min((p for p in (data.find(b"\x00\x00\x01\x67"), data.find(b"\x00\x00\x01\x27")) if p >= 0),
               default=-1)
    if hevc >= 0 and (h264 < 0 or hevc < h264):
        return 2
    return 1 if h264 >= 0 else 2


def decrypt_ps(data: bytes, key: str | bytes, header: int | None = None) -> bytes:
    from Crypto.Cipher import AES  # pycryptodome, installed with pyezvizapi

    k = key.encode() if isinstance(key, str) else key
    cipher = AES.new(k.ljust(16, b"\0")[:16], AES.MODE_ECB)
    if header is None:
        header = detect_header_size(data)
    ranges = _video_payload_ranges(data)
    # the video elementary stream, with a map back to file positions
    es = bytearray()
    pos: list[int] = []
    for s, e in ranges:
        es += data[s:e]
        pos.extend(range(s, e))
    out = bytearray(data)
    n = len(es)
    i = es.find(b"\x00\x00\x01")
    while 0 <= i < n:
        body = i + 3 + header
        if not _plausible_header(bytes(es[i + 3:i + 3 + header]), header):
            i = es.find(b"\x00\x00\x01", i + 3)
            continue
        # the NAL ends at the next start code with a valid header that lies
        # past this NAL's encrypted part (ciphertext can contain 00 00 01)
        limit = body + PREFIX
        j = es.find(b"\x00\x00\x01", body)
        while j >= 0 and j < limit and not _plausible_header(bytes(es[j + 3:j + 3 + header]), header):
            j = es.find(b"\x00\x00\x01", j + 3)
        nal_end = j if j >= 0 else n
        if nal_end > body:
            end = nal_end
            if end > body and es[end - 1] == 0 and j >= 0:
                end -= 1  # 4-byte start code: its leading zero isn't NAL data
            length = min(end - body, PREFIX)
            length -= length % BLOCK
            if length:
                plain = cipher.decrypt(bytes(es[body:body + length]))
                for off, b in enumerate(plain):
                    out[pos[body + off]] = b
        i = nal_end if j >= 0 else -1
    return bytes(out)
