"""Read an MP4's duration from its 'moov/mvhd' box.

Works whether the index is at the start (faststart) or at the end of the file,
and reads only the box headers and the small mvhd record, never the video data.
"""

from __future__ import annotations

import struct
from pathlib import Path

MAX_MOOV_BYTES = 64 * 1024 * 1024


def _boxes(fh, start: int, end: int):
    """Yield (type, payload_offset, payload_size) for boxes in [start, end)."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            return
        size, kind = struct.unpack(">I4s", header)
        header_len = 8
        if size == 1:  # 64-bit size
            large = fh.read(8)
            if len(large) < 8:
                return
            size = struct.unpack(">Q", large)[0]
            header_len = 16
        elif size == 0:  # box runs to the end
            size = end - pos
        if size < header_len:
            return
        yield kind, pos + header_len, size - header_len
        pos += size


def mp4_duration(path: Path) -> float | None:
    """Duration in seconds, or None if the file has no readable mvhd."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            file_end = fh.tell()
            for kind, off, size in _boxes(fh, 0, file_end):
                if kind != b"moov" or size > MAX_MOOV_BYTES:
                    continue
                for inner, ioff, isize in _boxes(fh, off, off + size):
                    if inner != b"mvhd":
                        continue
                    fh.seek(ioff)
                    data = fh.read(min(isize, 40))
                    version = data[0]
                    if version == 1 and len(data) >= 32:
                        timescale, duration = struct.unpack(">IQ", data[20:32])
                    elif len(data) >= 20:
                        timescale, duration = struct.unpack(">II", data[12:20])
                    else:
                        return None
                    if timescale == 0 or duration in (0, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
                        return None
                    return duration / timescale
    except OSError:
        return None
    return None
