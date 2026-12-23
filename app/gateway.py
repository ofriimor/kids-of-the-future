"""The Telegram gateway: the only process that talks to Telegram.

    python -m app.gateway

Telegram ends a login that is used from two network addresses at the same
time (AuthKeyDuplicatedError). Vercel runs many instances, each with its own
address, and during a deploy old and new instances overlap. So the website
never connects to Telegram itself: it asks this gateway for byte ranges
(``app.telegram_remote``), and the gateway is the one place the login lives.

* Exclusive: a lock file next to the session lets only one gateway run per
  login; a second one exits right away.
* Local only: it listens on 127.0.0.1. Expose it with an HTTPS tunnel (for
  example ``tailscale funnel``); every request except ``/health`` needs the
  shared secret ``RKTV_TELEGRAM_GATEWAY_TOKEN``.
* One Telegram connection, reused; Telethon reconnects after network drops;
  at most ``RKTV_GATEWAY_MAX_CONCURRENT`` downloads at once, the rest wait
  briefly in line; recently read video blocks are shared (``app.gateway_cache``).
* Browsers fetch video here directly with signed, expiring links (``/m/...``,
  see ``app.media_links``), so video traffic doesn't pass through Vercel.
* Episodes whose original isn't MP4 are served from their converted copy on
  this computer (``app.converted``, made by ``scripts.convert_media``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.catalog import Catalog, CatalogEpisode, load_catalog_file
from app.config import Settings, load_settings
from app.converted import ConvertedStore, read_range
from app.gateway_cache import BlockCache, CachingStreamer
from app.media_links import media_key
from app.media_links import verify as media_verify
from app.media_response import RangeNotSatisfiable, parse_range
from app.providers.base import EpisodeUnavailable, ProviderError

log = logging.getLogger("rktv.gateway")

MIN_TOKEN = 32
MAX_RANGE = 64 * 1024 * 1024
FAIL_WINDOW, MAX_FAILURES = 60, 20  # rejected requests per minute before the gateway stops answering them
VIDEO_HEADERS = {
    "accept-ranges": "bytes",
    "content-type": "video/mp4",
    "cache-control": "private, max-age=3600",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
    "cross-origin-resource-policy": "cross-origin",
}


class Stats:
    """Counters for /v1/stats. Traffic per month is kept in a small file (it survives restarts)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.started = time.time()
        self.active = 0
        self.requests = self.errors = self.unavailable = self.auth_failures = self.forged_links = 0
        self.busy_rejections = 0
        self.disk_reads = 0  # requests served from converted copies
        self.first_byte_ms: list[float] = []
        self.months: dict[str, int] = {}
        self.restarts = 0
        if path and path.exists():
            with contextlib.suppress(Exception):
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.months = {k: int(v) for k, v in saved.get("bytes_by_month", {}).items()}
                self.restarts = int(saved.get("starts", 0))
        self.restarts += 1
        self._dirty = True
        self.save()

    def sent(self, n: int) -> None:
        month = time.strftime("%Y-%m")
        self.months[month] = self.months.get(month, 0) + n
        self._dirty = True

    def first_byte(self, ms: float) -> None:
        self.first_byte_ms = (self.first_byte_ms + [ms])[-200:]

    def save(self) -> None:
        if not self.path or not self._dirty:
            return
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"bytes_by_month": self.months, "starts": self.restarts}), encoding="utf-8")
            tmp.replace(self.path)
            self._dirty = False

    def snapshot(self) -> dict:
        fb = sorted(self.first_byte_ms)
        month = time.strftime("%Y-%m")
        return {
            "up_seconds": round(time.time() - self.started), "starts": self.restarts, "active_streams": self.active,
            "requests": self.requests, "errors": self.errors, "unavailable": self.unavailable,
            "busy_rejections": self.busy_rejections, "auth_failures": self.auth_failures,
            "forged_links": self.forged_links, "disk_reads": self.disk_reads,
            "first_byte_ms_p50": round(fb[len(fb) // 2]) if fb else None,
            "first_byte_ms_p95": round(fb[int(len(fb) * 0.95)]) if fb else None,
            "gb_this_month": round(self.months.get(month, 0) / 1e9, 2),
            "gb_by_month": {k: round(v / 1e9, 2) for k, v in sorted(self.months.items())[-6:]},
            "memory_mb": _memory_mb(),
        }


def _memory_mb() -> float | None:
    """This process's resident memory, without extra dependencies."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            c = Counters()
            c.cb = ctypes.sizeof(c)
            psapi = ctypes.WinDLL("psapi")
            kernel = ctypes.WinDLL("kernel32")
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            if psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return round(c.WorkingSetSize / 1048576, 1)
            return None
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:  # noqa: BLE001
        return None
    return None


def create_gateway_app(settings: Settings, *, streamer=None, catalog: Catalog | None = None,
                       stats_path: Path | None = None, converted: ConvertedStore | None = None) -> FastAPI:
    token = settings.telegram_gateway_token.get_secret_value()
    if len(token) < MIN_TOKEN:
        raise SystemExit(f"Set RKTV_TELEGRAM_GATEWAY_TOKEN (at least {MIN_TOKEN} characters) in .env")
    if catalog is None:  # used only to ask the bot again when a message has moved
        catalog = load_catalog_file(settings.catalog_file) or Catalog(epoch=0, generated_at=0, shows=[], episodes=[])
    cache = BlockCache(settings.gateway_cache_mb * 1024 * 1024)
    if streamer is None:
        from app.vod.providers.channel_catalog import _memory_login  # no SQLite lock on the session file
        streamer = CachingStreamer(_memory_login(settings), catalog, cache, parallel=settings.gateway_telegram_parallel)
    link_key = media_key(token)
    slots = asyncio.Semaphore(settings.gateway_max_concurrent)
    max_response = settings.gateway_response_mb * 1024 * 1024
    stats = Stats(stats_path)
    origin = settings.site_origin
    store = converted or ConvertedStore(settings.converted_dir)

    async def save_stats_forever():
        while True:
            await asyncio.sleep(60)
            stats.save()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        saver = asyncio.create_task(save_stats_forever())
        yield
        saver.cancel()
        stats.save()
        gw = getattr(streamer, "_gateway", None)
        if gw is not None:
            with contextlib.suppress(Exception):
                await gw.close()

    app = FastAPI(title="Kids of the Future - Telegram gateway", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)

    failures: list[float] = []  # times of recent rejected requests (all clients: behind a tunnel they share one address)

    def reject(status: int, detail: str):
        now = time.monotonic()
        while failures and now - failures[0] > FAIL_WINDOW:
            failures.pop(0)
        if len(failures) >= MAX_FAILURES:
            raise HTTPException(429, "Too many failed requests", headers={"Retry-After": str(FAIL_WINDOW)})
        failures.append(now)
        stats.auth_failures += 1
        raise HTTPException(status, detail)

    def authorized(authorization: str = Header("")) -> None:
        scheme, _, given = authorization.partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(given.encode(), token.encode()):
            return  # the site is never locked out by someone else's failed attempts
        reject(401, "Unauthorized")

    async def take_slot() -> None:
        try:
            await asyncio.wait_for(slots.acquire(), settings.gateway_queue_seconds)
        except asyncio.TimeoutError:
            stats.busy_rejections += 1
            raise HTTPException(503, "Busy", headers={"Retry-After": "2"}) from None

    revoked: dict = {}  # set once Telegram says the login is gone: no more attempts until a restart

    def note_failure(exc: ProviderError) -> None:
        if "no longer valid" in str(exc):
            revoked.setdefault("reason", str(exc))
            log.error("Telegram login revoked: %s. Not contacting Telegram again until restart.", exc)

    def revoked_response() -> JSONResponse:
        return JSONResponse({"error": "telegram", "detail": revoked["reason"]}, status_code=503,
                            headers={"cache-control": "no-store", "retry-after": "60"})

    async def open_body(ep: CatalogEpisode, start: int, end: int, *, cache: bool = True):
        """(body, None) or (None, error response). Holds a slot while the body is streamed."""
        local = store.lookup(ep.doc_id, ep.size)
        if local is not None:  # a converted copy on this computer: no Telegram involved
            await take_slot()
            stats.requests += 1
            stats.disk_reads += 1
            return _released(_disk_body(local, start, end), slots, stats), None
        entry = store.index().get(str(ep.doc_id))
        if entry and entry.get("size") == ep.size:  # the copy was deleted: Telegram has only the original
            stats.unavailable += 1
            log.warning("Episode %s: converted copy missing", ep.id)
            return None, JSONResponse({"error": "unavailable"}, status_code=404, headers={"cache-control": "no-store"})
        if revoked:
            stats.errors += 1
            return None, revoked_response()
        await take_slot()
        stats.requests += 1
        t0 = time.monotonic()
        try:
            body = await (streamer.open_range(ep, start, end) if cache
                          else streamer.open_range(ep, start, end, cache=False))
        except EpisodeUnavailable:
            slots.release()
            stats.unavailable += 1
            return None, JSONResponse({"error": "unavailable"}, status_code=404, headers={"cache-control": "no-store"})
        except ProviderError as exc:
            slots.release()
            stats.errors += 1
            note_failure(exc)
            log.warning("Episode %s: %s", ep.id, exc)
            return None, JSONResponse({"error": "telegram", "detail": str(exc)}, status_code=503,
                                      headers={"cache-control": "no-store", "retry-after": "3"})
        except BaseException:
            slots.release()
            raise
        stats.first_byte((time.monotonic() - t0) * 1000)
        return _released(body, slots, stats), None

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/health", dependencies=[Depends(authorized)])
    async def telegram_health():
        if revoked:
            return {"telegram": revoked["reason"], "pid": os.getpid(), "up_seconds": round(time.time() - stats.started)}
        try:
            gw = await asyncio.wait_for(streamer._connected(), 20)
            await asyncio.wait_for(gw._guard(gw.client.get_me()), 20)
            state = "ok"
        except ProviderError as exc:
            note_failure(exc)
            state = str(exc)
        except Exception as exc:  # noqa: BLE001 - only the error type, never details
            state = f"failed: {type(exc).__name__}"
        return {"telegram": state, "pid": os.getpid(), "up_seconds": round(time.time() - stats.started)}

    @app.get("/v1/stats", dependencies=[Depends(authorized)])
    async def gateway_stats():
        return {**stats.snapshot(), **cache.stats(), "max_concurrent": settings.gateway_max_concurrent,
                "flood_waits": getattr(streamer, "flood_waits", 0),
                "converted_episodes": len(store.index()),
                "login_revoked": bool(revoked)}

    @app.get("/v1/range", dependencies=[Depends(authorized)])
    async def byte_range(
        id: str, show_id: str, message_id: int = Query(gt=0), doc_id: int = Query(), size: int = Query(gt=0),
        start: int = Query(ge=0), end: int = Query(ge=0), bulk: bool = False,
    ):
        """A byte range for the site (fallback link) or, with ``bulk``, for the converter (not cached)."""
        if end < start or end >= size or end - start + 1 > MAX_RANGE:
            raise HTTPException(416, "Bad range")
        try:
            ep = CatalogEpisode(id=id, show_id=show_id, season=1, episode=1, duration_seconds=1,
                                message_id=message_id, doc_id=doc_id, size=size, mime_type="video/mp4")
        except ValueError:
            raise HTTPException(422, "Bad episode") from None
        body, error = await open_body(ep, start, end, cache=not bulk)
        if error is not None:
            return error
        return StreamingResponse(body, media_type="application/octet-stream",
                                 headers={"content-length": str(end - start + 1), "cache-control": "no-store"})

    @app.get("/v1/messages", dependencies=[Depends(authorized)])
    async def messages(ids: str = Query(pattern=r"^\d{1,12}(,\d{1,12}){0,99}$")):
        """Caption and file name of up to 100 of the bot's messages (to check season/episode numbers)."""
        from app.providers.telegram_provider import to_bot_message

        if revoked:
            return revoked_response()
        try:
            gw = await streamer._connected()
            found = await gw._guard(gw.client.get_messages(gw.bot, ids=[int(i) for i in ids.split(",")]))
        except ProviderError as exc:
            note_failure(exc)
            return JSONResponse({"error": "telegram", "detail": str(exc)}, status_code=503)
        except Exception:
            log.exception("Reading messages failed")
            return JSONResponse({"error": "telegram"}, status_code=503)
        out = []
        for m in found:
            if m is None:
                continue
            try:
                bm = to_bot_message(m)
            except Exception:
                log.exception("Message %s couldn't be read", getattr(m, "id", "?"))
                continue
            v = bm.video
            out.append({"id": bm.id, "text": bm.text, "doc_id": v.doc_id if v else None,
                        "file_name": v.file_name if v else None, "duration": v.duration if v else None})
        return {"messages": out}

    @app.post("/v1/prefetch", dependencies=[Depends(authorized)])
    async def prefetch(
        id: str, show_id: str, message_id: int = Query(gt=0), doc_id: int = Query(), size: int = Query(gt=0),
    ):
        """Start reading an episode's first blocks (called while the sponsor screen is shown)."""
        try:
            ep = CatalogEpisode(id=id, show_id=show_id, season=1, episode=1, duration_seconds=1,
                                message_id=message_id, doc_id=doc_id, size=size, mime_type="video/mp4")
        except ValueError:
            raise HTTPException(422, "Bad episode") from None
        if hasattr(streamer, "warm"):
            task = asyncio.create_task(streamer.warm(ep))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return {"status": "started"}

    # ------------------------------------------------------------ the browser's video (signed links)
    @app.api_route("/m/{link}", methods=["GET", "HEAD", "OPTIONS"])
    async def video(link: str, request: Request):
        cors = {"access-control-allow-origin": origin, "vary": "origin",
                "access-control-expose-headers": "content-range, content-length, accept-ranges"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers={**cors, "access-control-allow-methods": "GET, HEAD",
                                                      "access-control-allow-headers": "range",
                                                      "access-control-max-age": "600"})
        claim = media_verify(link_key, link, time.time())
        if claim is None:
            stats.forged_links += 1
            reject(403, "This video link is invalid or has expired")
        size = claim.size
        try:
            byte_range = parse_range(request.headers.get("range"), size, max_response)
        except RangeNotSatisfiable:
            return Response(status_code=416, headers={**cors, "content-range": f"bytes */{size}",
                                                      "cache-control": "no-store"})
        if request.method == "HEAD":
            return Response(status_code=200, headers={**VIDEO_HEADERS, **cors, "content-length": str(size)})
        if byte_range is None:  # no Range header: a full response, capped like any other
            start, end, status = 0, min(size, max_response) - 1, 200 if size <= max_response else 206
        else:
            (start, end), status = byte_range, 206
        end = min(end, start + max_response - 1)
        body, error = await open_body(claim.episode(), start, end)
        if error is not None:
            error.headers.update(cors)
            return error
        headers = {**VIDEO_HEADERS, **cors, "content-length": str(end - start + 1)}
        if status == 206:
            headers["content-range"] = f"bytes {start}-{end}/{size}"
        return StreamingResponse(body, status_code=status, headers=headers)

    return app


async def _released(body: AsyncIterator[bytes], slots: asyncio.Semaphore, stats: Stats) -> AsyncIterator[bytes]:
    stats.active += 1
    try:
        async for chunk in body:
            stats.sent(len(chunk))
            yield chunk
    except Exception as exc:
        stats.errors += 1
        log.warning("Stream broke: %s: %s", type(exc).__name__, exc, exc_info=True)
        raise
    finally:
        stats.active -= 1
        slots.release()
        with contextlib.suppress(Exception):
            await body.aclose()


async def _disk_body(path: Path, start: int, end: int) -> AsyncIterator[bytes]:
    """A converted copy's bytes, read in a worker thread so the event loop never waits on the disk."""
    pieces = read_range(path, start, end)
    try:
        while (chunk := await asyncio.to_thread(next, pieces, None)) is not None:
            yield chunk
    finally:
        pieces.close()


# ---------------------------------------------------------------- exclusive ownership
class AlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def exclusive_lock(path: Path):
    """Hold an OS lock on ``path`` for as long as the gateway runs (released if the process dies)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")  # noqa: SIM115 - held open on purpose
    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AlreadyRunning(f"Another gateway already owns this Telegram login ({path})") from None
        yield
    finally:
        f.close()


def main() -> int:
    from logging.handlers import RotatingFileHandler

    from app.config import PROJECT_ROOT

    log_file = PROJECT_ROOT / "data" / "gateway.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(),
                                  RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")])
    logging.getLogger("telethon").setLevel(logging.WARNING)
    settings = load_settings()
    if settings.serverless:
        print("The gateway must run on one persistent machine, not on a serverless host.")
        return 1
    if settings.telegram_session_string.get_secret_value().strip():
        print("Unset RKTV_TELEGRAM_SESSION_STRING here: the gateway uses this computer's own login file.")
        return 1
    if not settings.telegram_session.exists():
        print("No Telegram login on this computer. Run: python -m scripts.telegram_login")
        return 1
    import uvicorn

    try:
        with exclusive_lock(settings.telegram_session.with_suffix(".gateway.lock")):
            app = create_gateway_app(settings, stats_path=settings.telegram_session.parent / "gateway-stats.json")
            log.info("Telegram gateway on http://127.0.0.1:%d", settings.gateway_port)
            uvicorn.run(app, host="127.0.0.1", port=settings.gateway_port, log_level="warning",
                        proxy_headers=False, access_log=False)
    except AlreadyRunning as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
