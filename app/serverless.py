"""Serverless mode (Vercel): the channel without a background process.

* ``/api/channel/*`` works the timetable out from the clock and
  ``config/catalog.json`` on every request (see ``app.timetable``).
* ``/api/media/{id}`` streams the requested byte range straight from Telegram
  (see ``app.telegram_stream``). Nothing is stored on the server.
* ``/api/vod/*`` is the on-demand library in stateless mode (see ``app.vod.service``).

The page and the player are the same as in local mode.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.catalog import Catalog, load_catalog_file
from app.config import Settings
from app.media_response import RangeNotSatisfiable, parse_range
from app.models import (
    HealthResponse,
    LiveResponse,
    MediaInfo,
    MediaState,
    NextResponse,
    ScheduleResponse,
    ShowsResponse,
    ShowView,
    SlotView,
)
from app.providers.base import EpisodeUnavailable, ProviderError
from app.telegram_stream import TelegramStreamer, shared_streamer  # TelegramStreamer or RemoteStreamer
from app.media_links import direct_url
from app.timetable import Timetable

log = logging.getLogger("retro_kids_tv.serverless")

MSG_NO_CATALOG = "אין עדיין רשימת פרקים"
MSG_NOT_CONFIGURED = "השידור עוד לא הוגדר"
LIVE_LINK_SECONDS = 6 * 3600  # signed gateway links: longer than any episode; each poll gets a fresh one


def create_serverless_app(
    settings: Settings,
    *,
    catalog: Catalog | None = None,
    streamer: TelegramStreamer | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    from app.main import find_bn_oria, install_common

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if catalog is None:
        catalog = load_catalog_file(settings.catalog_file)
        if catalog is None:
            log.warning("No catalog at %s: run python -m scripts.build_catalog", settings.catalog_file)
            catalog = Catalog(epoch=0, generated_at=0, shows=[], episodes=[])
    timetable = Timetable(catalog)
    streamer = streamer or shared_streamer(settings, catalog)
    by_media_id = {ep.media_id: ep for ep in catalog.episodes if ep.playable}
    max_range = settings.serverless_range_mb * 1024 * 1024

    app = FastAPI(title="Kids of the Future", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)
    install_common(app, settings)
    from app.vod.api import build_vod_router

    from app.vod.service import VodService

    # VOD, stateless: each instance builds its catalog on its first request
    # (see VodService.ensure_fresh). Built lazily so a broken VOD config never
    # stops the live channel from starting.
    vod_state: dict = {}

    def get_vod(request: Request) -> VodService | None:
        if "svc" not in vod_state:
            try:
                vod_state["svc"] = VodService.build(settings, clock)
            except Exception:
                log.exception("VOD not started")
                vod_state["svc"] = None
        return vod_state["svc"]

    app.include_router(build_vod_router(settings, get_vod))

    # ------------------------------------------------------------ timetable
    def status() -> tuple[str, str | None]:
        if timetable.empty:
            return "off_air", MSG_NO_CATALOG
        if not streamer.configured:
            return "off_air", MSG_NOT_CONFIGURED
        return "on_air", None

    def _media_info(ep, now: float) -> MediaInfo:
        local = f"/api/media/{ep.media_id}"
        direct = direct_url(settings, ep, now + LIVE_LINK_SECONDS)
        return MediaInfo(media_id=ep.media_id, url=direct or local, fallback_url=local if direct else None)

    def views(now: float, count: int) -> list[SlotView]:
        out = []
        for ep, start in timetable.slots(now, count):
            dur = ep.duration_seconds
            offset = min(max(0.0, now - start), dur)
            out.append(
                SlotView(
                    slot_id=timetable.slot_key(ep, start),
                    show_id=ep.show_id,
                    show_title=catalog.to_episode(ep).show_title,
                    title=ep.title,
                    season=ep.season,
                    episode=ep.episode,
                    duration_seconds=dur,
                    duration_estimated=ep.duration_estimated,
                    start_time=start,
                    end_time=start + dur,
                    offset_seconds=round(offset, 2),
                    progress=round(offset / dur, 4),
                    media_state=MediaState.READY,
                    media=_media_info(ep, now),
                )
            )
        return out

    async def telegram_check() -> tuple[str, str | None]:
        import asyncio
        import hashlib

        raw = settings.telegram_session_string.get_secret_value().strip()
        fingerprint = hashlib.sha256(raw.encode()).hexdigest()[:8] if raw else None
        try:
            if hasattr(streamer, "check"):  # through the gateway
                return await asyncio.wait_for(streamer.check(), 30), fingerprint
            gw = await asyncio.wait_for(streamer._connected(), 20)
            await asyncio.wait_for(gw._guard(gw.client.get_me()), 20)
            return "ok", fingerprint
        except ProviderError as exc:
            return str(exc), fingerprint
        except Exception as exc:  # noqa: BLE001 - only the error type, never details
            return f"failed: {type(exc).__name__}", fingerprint

    @app.get("/health", response_model=HealthResponse)
    async def health(telegram: bool = False):
        tg, fp = await telegram_check() if telegram else (None, None)
        return HealthResponse(
            telegram=tg,
            session_fingerprint=fp,
            status="ok",
            provider="telegram-serverless",
            channel_status=status()[0],
            catalog_episodes=len(by_media_id),
            media={},
            workspace_bytes=0,
            font_installed=find_bn_oria("regular") is not None,
        )

    # ------------------------------------------------------------ public status (green/red only)
    status_cache: dict = {}

    @app.get("/api/status")
    async def public_status():
        now = time.monotonic()
        if status_cache.get("at", -1e9) + 30 < now:  # at most one gateway check per 30 s per instance
            state = await telegram_check() if streamer.configured else ("not configured", None)
            tg = state[0]
            gateway_up = streamer.configured and "not reachable" not in tg and "answered" not in tg
            status_cache.update(at=now, body={"site": True, "gateway": bool(gateway_up), "telegram": tg == "ok",
                                              "episodes": len(by_media_id)})
        return JSONResponse(status_cache["body"], headers={"cache-control": "no-store"})

    @app.get("/status", include_in_schema=False)
    async def status_page():
        from fastapi.responses import FileResponse

        from app.main import STATIC_DIR

        return FileResponse(STATIC_DIR / "status.html", headers={"cache-control": "no-cache"})

    @app.get("/api/channel/live", response_model=LiveResponse)
    async def live():
        now = clock()
        st, message = status()
        if st != "on_air":
            return LiveResponse(status=st, server_time=now, now=None, next=None, message=message)
        current, nxt = views(now, 2)
        return LiveResponse(status="on_air", server_time=now, now=current, next=nxt)

    @app.get("/api/channel/schedule", response_model=ScheduleResponse)
    async def schedule():
        now = clock()
        st, _ = status()
        slots = views(now, settings.schedule_lookahead) if st == "on_air" else []
        return ScheduleResponse(status=st, server_time=now, slots=slots)

    @app.get("/api/channel/next", response_model=NextResponse)
    async def next_up():
        now = clock()
        slots = views(now, 2) if status()[0] == "on_air" else []
        return NextResponse(server_time=now, next=slots[1] if len(slots) > 1 else None)

    @app.get("/api/shows", response_model=ShowsResponse)
    async def shows():
        counts: dict[str, int] = {}
        for ep in by_media_id.values():
            counts[ep.show_id] = counts.get(ep.show_id, 0) + 1
        return ShowsResponse(
            shows=[ShowView(**s.model_dump(), episode_count=counts[s.id]) for s in timetable.shows]
        )

    @app.post("/api/channel/restart")
    async def restart():
        raise HTTPException(403, "Not available on Vercel: the timetable follows the clock")

    # ------------------------------------------------------------ media
    @app.api_route("/api/media/{media_id}", methods=["GET", "HEAD"])
    async def media(media_id: str, request: Request):
        ep = by_media_id.get(media_id)
        if ep is None:
            raise HTTPException(404, "Unknown media")
        size = ep.size
        headers = {
            "accept-ranges": "bytes",
            "cache-control": "private, max-age=3600",
            "content-type": "video/mp4",
        }
        try:
            byte_range = parse_range(request.headers.get("range"), size, max_range)
        except RangeNotSatisfiable:
            return JSONResponse(
                {"error": "range_not_satisfiable", "detail": None},
                status_code=416,
                headers={"content-range": f"bytes */{size}"},
            )
        if request.method == "HEAD":
            return Response(status_code=200, headers={**headers, "content-length": str(size)})
        # Each response is at most max_range bytes; the browser asks for the rest.
        start, end = byte_range or (0, size - 1)
        end = min(end, start + max_range - 1)
        if not streamer.configured:
            raise HTTPException(503, MSG_NOT_CONFIGURED)
        try:
            body = await streamer.open_range(ep, start, end)
        except EpisodeUnavailable as exc:
            log.warning("Episode %s unavailable: %s", ep.id, exc)
            raise HTTPException(404, "Episode unavailable") from None
        except ProviderError as exc:
            log.warning("Episode %s: %s", ep.id, exc)
            raise HTTPException(503, "Telegram is not reachable right now", headers={"Retry-After": "3"}) from None
        headers.update({"content-range": f"bytes {start}-{end}/{size}", "content-length": str(end - start + 1)})
        return StreamingResponse(body, status_code=206, headers=headers)

    return app
