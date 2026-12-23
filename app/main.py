"""FastAPI entry point: ``uvicorn app.main:app --reload``."""

from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.channel import ChannelService
from app.config import PROJECT_ROOT, Settings, load_settings
from app.media_response import RangeNotSatisfiable, TrackedFileResponse, parse_range
from app.models import (
    HealthResponse,
    LiveResponse,
    NextResponse,
    ScheduleResponse,
    ShowsResponse,
    ShowView,
)
from app.providers import ContentProvider, build_provider
from app.video_manager import MediaBusy, MediaNotFound, MediaNotReady

log = logging.getLogger("retro_kids_tv")
STATIC_DIR = PROJECT_ROOT / "static"
FONTS_DIR = STATIC_DIR / "fonts"
FONT_TYPES = {".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".otf": "font/otf"}
FONT_PREFERENCE = [".woff2", ".woff", ".ttf", ".otf"]  # smallest/best web format first


def find_bn_oria(weight: str):
    """Locate a BN Oria file dropped into static/fonts, whatever its exact name.

    Files whose name contains "bold"/"black"/"heavy" count as the bold face;
    anything else containing "oria" counts as regular. Only names from our own
    directory listing are used, never user input.
    """
    try:
        files = [p for p in FONTS_DIR.iterdir() if p.is_file() and p.suffix.lower() in FONT_TYPES]
    except FileNotFoundError:
        return None
    oria = [p for p in files if "oria" in p.name.lower()]
    heavy = ("bold", "black", "heavy")
    if weight == "bold":
        matches = [p for p in oria if any(w in p.name.lower() for w in heavy)]
    else:
        matches = [p for p in oria if not any(w in p.name.lower() for w in heavy)]
    matches.sort(key=lambda p: FONT_PREFERENCE.index(p.suffix.lower()))
    return matches[0] if matches else None
MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

def build_csp(media_origin: str | None = None) -> str:
    """The page's Content-Security-Policy. ``media_origin``: the Telegram gateway, when
    browsers fetch video from it directly (signed links)."""
    media = f"'self' {media_origin}" if media_origin else "'self'"
    return (
        f"default-src 'self'; img-src 'self' data:; media-src {media}; script-src 'self'; "
        "style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )


CSP = build_csp()


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (does not buffer streaming responses)."""

    def __init__(self, app: ASGIApp, csp: str = CSP) -> None:
        self.app = app
        self.csp = csp.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")

        async def _send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                ]
                if not path.startswith("/api/"):
                    headers.append((b"content-security-policy", self.csp))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, _send)


def install_common(app: FastAPI, settings: Settings | None = None) -> None:
    """Middleware, error handlers, the page, fonts and static files (both modes)."""
    from app.media_links import gateway_origin

    app.add_middleware(SecurityHeadersMiddleware, csp=build_csp(gateway_origin(settings) if settings else None))

    # ------------------------------------------------------------ errors
    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        # Errors are never cached: right after a deploy an old instance may still
        # answer 404 for a new file, and a cached 404 would outlive the deploy.
        return JSONResponse(
            {"error": _error_name(exc.status_code), "detail": exc.detail},
            status_code=exc.status_code,
            headers={"cache-control": "no-store", **(getattr(exc, "headers", None) or {})},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        return JSONResponse({"error": "invalid_request", "detail": "Invalid request parameters"}, status_code=422)

    # ------------------------------------------------------------ pages
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"cache-control": "no-cache"})

    # iOS "Add to Home Screen" also looks for these at the site root.
    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    async def apple_touch_icon():
        return FileResponse(STATIC_DIR / "apple-touch-icon.png", media_type="image/png",
                            headers={"cache-control": "public, max-age=86400"})

    @app.get("/site.webmanifest", include_in_schema=False)
    async def web_manifest():
        return FileResponse(STATIC_DIR / "site.webmanifest", media_type="application/manifest+json",
                            headers={"cache-control": "public, max-age=3600"})

    @app.get("/fonts/bn-oria/{weight}", include_in_schema=False)
    async def bn_oria(weight: str):
        if weight not in ("regular", "bold"):
            raise HTTPException(404, "Unknown font weight")
        path = find_bn_oria(weight)
        if path is None:
            raise HTTPException(404, "BN Oria font file not installed")
        return FileResponse(
            path,
            media_type=FONT_TYPES[path.suffix.lower()],
            headers={"cache-control": "public, max-age=86400"},
        )

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def create_app(
    settings: Settings | None = None,
    provider: ContentProvider | None = None,
    clock: Callable[[], float] = time.time,
    run_loop: bool = True,
    vod=None,
) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        prov = provider or build_provider(settings)
        channel = ChannelService(settings, prov, clock)
        app.state.channel = channel
        await channel.start(run_loop=run_loop)
        from app.vod.service import VodService

        app.state.vod = VodService.build(settings) if vod is None else vod
        if app.state.vod is not None:
            await app.state.vod.start(run_sync=run_loop)
            log.info("VOD library on (%d provider(s))", len(app.state.vod.providers))
        log.info("Kids of the Future is on air (provider=%s, workspace=%s)", prov.name, settings.workspace_dir)
        font = find_bn_oria("regular")
        if font:
            log.info("BN Oria font found: %s", font.name)
        else:
            log.warning("BN Oria font not found in static/fonts; the UI uses fallback fonts (see static/fonts/README.md)")
        try:
            yield
        finally:
            if app.state.vod is not None:
                await app.state.vod.stop()
            await channel.stop()
            log.info("Channel stopped; temporary files cleaned up")

    app = FastAPI(title="Kids of the Future", version="1.0.0", lifespan=lifespan)
    install_common(app)

    def channel_of(request: Request) -> ChannelService:
        return request.app.state.channel

    from app.vod.api import build_vod_router

    app.include_router(build_vod_router(settings, lambda request: getattr(request.app.state, "vod", None)))

    # ------------------------------------------------------------ API
    @app.get("/health", response_model=HealthResponse)
    async def health(request: Request):
        ch = channel_of(request)
        return HealthResponse(
            status="ok",
            provider=ch.provider.name,
            channel_status=ch.status(),
            catalog_episodes=len(ch.scheduler.catalog),
            media=ch.videos.state_counts(),
            workspace_bytes=ch.videos.workspace_bytes(),
            font_installed=find_bn_oria("regular") is not None,
        )

    @app.get("/api/channel/live", response_model=LiveResponse)
    async def live(request: Request):
        return channel_of(request).live()

    @app.get("/api/channel/schedule", response_model=ScheduleResponse)
    async def schedule(request: Request):
        ch = channel_of(request)
        return ScheduleResponse(status=ch.status(), server_time=ch.clock(), slots=ch.schedule())

    @app.get("/api/channel/next", response_model=NextResponse)
    async def next_up(request: Request):
        ch = channel_of(request)
        live_view = ch.live()
        return NextResponse(server_time=live_view.server_time, next=live_view.next)

    @app.get("/api/shows", response_model=ShowsResponse)
    async def shows(request: Request):
        ch = channel_of(request)
        counts: dict[str, int] = {}
        for ep in ch.scheduler.catalog.values():
            counts[ep.show_id] = counts.get(ep.show_id, 0) + 1
        return ShowsResponse(
            shows=[ShowView(**s.model_dump(), episode_count=counts.get(s.id, 0)) for s in ch.shows]
        )

    @app.post("/api/channel/restart")
    async def restart(request: Request, x_admin_token: str | None = Header(default=None)):
        expected = settings.admin_token.get_secret_value()
        if not expected:
            raise HTTPException(403, "Admin endpoint is disabled (set RKTV_ADMIN_TOKEN to enable)")
        if not x_admin_token or not secrets.compare_digest(x_admin_token, expected):
            raise HTTPException(401, "Invalid admin token")
        ch = channel_of(request)
        await ch.restart()
        return {"status": "restarted", "channel_status": ch.status()}

    @app.api_route("/api/media/{media_id}", methods=["GET", "HEAD"], include_in_schema=True)
    async def media(media_id: str, request: Request):
        if not MEDIA_ID_RE.fullmatch(media_id):
            raise HTTPException(404, "Unknown media")
        videos = channel_of(request).videos
        try:
            entry = videos.acquire(media_id)
        except MediaNotFound:
            raise HTTPException(404, "Unknown or expired media") from None
        except MediaNotReady:
            raise HTTPException(409, "Media is not ready yet", headers={"Retry-After": "2"}) from None
        except MediaBusy:
            raise HTTPException(503, "Too many concurrent requests", headers={"Retry-After": "1"}) from None
        try:
            size = entry.size
            byte_range = parse_range(request.headers.get("range"), size, settings.max_range_chunk_mb * 1024 * 1024)
            return TrackedFileResponse(
                entry.path,
                size=size,
                byte_range=byte_range,
                on_close=lambda: videos.release(entry),
                send_body=request.method == "GET",
            )
        except RangeNotSatisfiable:
            videos.release(entry)
            return JSONResponse(
                {"error": "range_not_satisfiable", "detail": None},
                status_code=416,
                headers={"content-range": f"bytes */{entry.size}"},
            )
        except Exception:
            videos.release(entry)
            raise

    return app


def _error_name(code: int) -> str:
    return {
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "not_ready",
        503: "busy",
    }.get(code, "error")


def default_app() -> FastAPI:
    """The app uvicorn / Vercel load: serverless mode on Vercel, the full channel elsewhere."""
    settings = load_settings()
    if settings.serverless:
        from app.serverless import create_serverless_app

        return create_serverless_app(settings)
    return create_app(settings)


app = default_app()
