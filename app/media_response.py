"""HTTP Range support for temporary video files.

Why not just ``FileResponse``? Recent Starlette versions do support Range
requests in FileResponse, but we need two things it does not give us:

1. A reliable "the client is done with this file" signal. We release the
   VideoManager reader count in a ``finally`` that runs when the ASGI response
   finishes, fails, or the client disconnects. Exiting a ``with`` block in the
   route handler happens *before* the browser has received the bytes.
2. Short-lived connections. Open-ended ranges (``bytes=N-``, what browsers send
   for video) are capped to ``max_chunk`` bytes. The browser simply asks for the
   next range. This keeps no connection open for a whole episode, so files can
   be deleted promptly and Ctrl+C / reloads do not hang on "waiting for
   connections to close".
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from pathlib import Path

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

READ_SIZE = 256 * 1024
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class RangeNotSatisfiable(Exception):
    pass


def parse_range(header: str | None, size: int, max_chunk: int) -> tuple[int, int] | None:
    """Return an inclusive (start, end) byte range, or None to serve the whole file.

    Malformed or multi-range headers are ignored (RFC 9110 allows that) and the
    full file is served. Raises RangeNotSatisfiable for out-of-bounds ranges.
    """
    if not header:
        return None
    m = _RANGE_RE.match(header.strip().replace(" ", ""))
    if not m:
        return None
    first, last = m.groups()
    if first == "" and last == "":
        return None
    if size == 0:
        raise RangeNotSatisfiable
    if first == "":  # suffix range: last N bytes
        length = int(last)
        if length == 0:
            raise RangeNotSatisfiable
        return max(0, size - length), size - 1
    start = int(first)
    if start >= size:
        raise RangeNotSatisfiable
    if last == "":
        end = min(size - 1, start + max_chunk - 1)
    else:
        end = int(last)
        if end < start:
            return None  # syntactically invalid -> ignore header
        end = min(end, size - 1)
    return start, end


class TrackedFileResponse(Response):
    """Streams [start, end] of ``path`` and calls ``on_close`` exactly once when done."""

    def __init__(
        self,
        path: Path,
        *,
        size: int,
        byte_range: tuple[int, int] | None,
        on_close: Callable[[], None],
        media_type: str = "video/mp4",
        send_body: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.path = path
        self.start, self.end = byte_range if byte_range else (0, size - 1)
        self.length = max(0, self.end - self.start + 1)
        self.send_body = send_body
        self._on_close = on_close
        self._closed = False
        headers = {
            "accept-ranges": "bytes",
            "content-length": str(self.length),
            "cache-control": "no-store",
            **(extra_headers or {}),
        }
        status = 200
        if byte_range is not None:
            status = 206
            headers["content-range"] = f"bytes {self.start}-{self.end}/{size}"
        super().__init__(status_code=status, headers=headers, media_type=media_type)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._on_close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            fh = open(self.path, "rb")  # noqa: SIM115 - closed in finally
        except OSError:
            self.close()
            raise
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            if not self.send_body or self.length == 0:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            pump = asyncio.create_task(self._pump(fh, send))
            watch = asyncio.create_task(self._wait_disconnect(receive))
            done, pending = await asyncio.wait({pump, watch}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if pump in done and pump.exception() is not None:
                exc = pump.exception()
                if not isinstance(exc, OSError):  # broken pipe etc. = client went away
                    raise exc
        finally:
            fh.close()  # close BEFORE releasing so Windows can delete the file
            self.close()

    async def _pump(self, fh, send: Send) -> None:
        fh.seek(self.start)
        remaining = self.length
        while remaining > 0:
            chunk = fh.read(min(READ_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            await send({"type": "http.response.body", "body": chunk, "more_body": remaining > 0})
        if remaining > 0:  # file shorter than expected; terminate the response
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    @staticmethod
    async def _wait_disconnect(receive: Receive) -> None:
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
