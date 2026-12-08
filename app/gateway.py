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
  at most ``RKTV_GATEWAY_MAX_CONCURRENT`` downloads at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse

from app.catalog import Catalog, CatalogEpisode, load_catalog_file
from app.config import Settings, load_settings
from app.providers.base import EpisodeUnavailable, ProviderError
from app.telegram_stream import TelegramStreamer

log = logging.getLogger("rktv.gateway")

MIN_TOKEN = 32
MAX_RANGE = 64 * 1024 * 1024
FAIL_WINDOW, MAX_FAILURES = 60, 20  # rejected requests per minute before the gateway stops answering them


def create_gateway_app(settings: Settings, *, streamer=None, catalog: Catalog | None = None) -> FastAPI:
    token = settings.telegram_gateway_token.get_secret_value()
    if len(token) < MIN_TOKEN:
        raise SystemExit(f"Set RKTV_TELEGRAM_GATEWAY_TOKEN (at least {MIN_TOKEN} characters) in .env")
    if catalog is None:  # used only to ask the bot again when a message has moved
        catalog = load_catalog_file(settings.catalog_file) or Catalog(epoch=0, generated_at=0, shows=[], episodes=[])
    if streamer is None:
        from app.vod.providers.channel_catalog import _memory_login  # no SQLite lock on the session file
        streamer = TelegramStreamer(_memory_login(settings), catalog)
    slots = asyncio.Semaphore(settings.gateway_max_concurrent)
    started = time.time()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        gw = getattr(streamer, "_gateway", None)
        if gw is not None:
            with contextlib.suppress(Exception):
                await gw.close()

    app = FastAPI(title="Retro Kids TV - Telegram gateway", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)

    failures: list[float] = []  # times of recent rejected requests (all clients: behind a tunnel they share one address)

    def authorized(authorization: str = Header("")) -> None:
        scheme, _, given = authorization.partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(given.encode(), token.encode()):
            return  # the site is never locked out by someone else's failed attempts
        now = time.monotonic()
        while failures and now - failures[0] > FAIL_WINDOW:
            failures.pop(0)
        if len(failures) >= MAX_FAILURES:
            raise HTTPException(429, "Too many failed requests", headers={"Retry-After": str(FAIL_WINDOW)})
        failures.append(now)
        raise HTTPException(401, "Unauthorized")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/health", dependencies=[Depends(authorized)])
    async def telegram_health():
        try:
            gw = await asyncio.wait_for(streamer._connected(), 20)
            await asyncio.wait_for(gw._guard(gw.client.get_me()), 20)
            state = "ok"
        except ProviderError as exc:
            state = str(exc)
        except Exception as exc:  # noqa: BLE001 - only the error type, never details
            state = f"failed: {type(exc).__name__}"
        return {"telegram": state, "pid": os.getpid(), "up_seconds": round(time.time() - started)}

    @app.get("/v1/range", dependencies=[Depends(authorized)])
    async def byte_range(
        id: str, show_id: str, message_id: int = Query(gt=0), doc_id: int = Query(), size: int = Query(gt=0),
        start: int = Query(ge=0), end: int = Query(ge=0),
    ):
        if end < start or end >= size or end - start + 1 > MAX_RANGE:
            raise HTTPException(416, "Bad range")
        try:
            ep = CatalogEpisode(id=id, show_id=show_id, season=1, episode=1, duration_seconds=1,
                                message_id=message_id, doc_id=doc_id, size=size, mime_type="video/mp4")
        except ValueError:
            raise HTTPException(422, "Bad episode") from None
        await slots.acquire()
        try:
            body = await streamer.open_range(ep, start, end)
        except EpisodeUnavailable:
            slots.release()
            return JSONResponse({"error": "unavailable"}, status_code=404)
        except ProviderError as exc:
            slots.release()
            log.warning("Episode %s: %s", id, exc)
            return JSONResponse({"error": "telegram", "detail": str(exc)}, status_code=503)
        except BaseException:
            slots.release()
            raise
        return StreamingResponse(_released(body, slots), media_type="application/octet-stream",
                                 headers={"content-length": str(end - start + 1), "cache-control": "no-store"})

    return app


async def _released(body: AsyncIterator[bytes], slots: asyncio.Semaphore) -> AsyncIterator[bytes]:
    try:
        async for chunk in body:
            yield chunk
    finally:
        slots.release()
        with contextlib.suppress(Exception):
            await body.aclose()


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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
            app = create_gateway_app(settings)
            log.info("Telegram gateway on http://127.0.0.1:%d", settings.gateway_port)
            uvicorn.run(app, host="127.0.0.1", port=settings.gateway_port, log_level="warning",
                        proxy_headers=False, access_log=False)
    except AlreadyRunning as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
