"""HTTP routes for VOD: public catalog and playback, plus the admin API.

Admin routes need the header ``X-Admin-Token`` equal to ``RKTV_ADMIN_TOKEN``;
they are disabled while that setting is empty.
"""

from __future__ import annotations

import logging
import secrets
from typing import Literal
from collections.abc import Callable

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from app.config import PROJECT_ROOT, Settings
from app.media_response import RangeNotSatisfiable, parse_range
from app.vod.models import CatalogResponse, PlayResponse, ShowDetail, VodStatus
from app.vod.providers.base import MediaUnavailable, ProviderRateLimited, VodProviderError
from app.vod.service import AccessPending, ReadOnly, RetrievalFailed, VodNotFound, VodService

log = logging.getLogger("rktv.vod.api")
STATIC_DIR = PROJECT_ROOT / "static"
NO_STORE = {"cache-control": "no-store"}


async def _prepend(first: bytes, rest):
    if first:
        yield first
    async for chunk in rest:
        yield chunk


class StatusChange(BaseModel):
    status: str


class KillSwitch(BaseModel):
    on: bool


class SyncRequest(BaseModel):
    provider_id: str | None = None


class AccessProof(BaseModel):
    proof: str | None = None


READ_ONLY = "Read-only on this host (Vercel): change config/vod.json or the environment and redeploy"


def build_vod_router(settings: Settings, get_service: Callable[[Request], VodService | None]) -> APIRouter:
    async def refresh(request: Request) -> None:
        svc = get_service(request)
        if svc is not None:
            try:
                await svc.ensure_fresh()
            except Exception:  # serve what we have; the sync logs its own errors
                log.exception("VOD refresh failed")

    router = APIRouter(dependencies=[Depends(refresh)])

    def service(request: Request) -> VodService:
        svc = get_service(request)
        if svc is None or not svc.enabled:
            raise HTTPException(404, "VOD is not available")
        return svc

    # ------------------------------------------------------------ public
    @router.get("/api/vod/status", response_model=VodStatus)
    async def status(request: Request):
        svc = get_service(request)
        if svc is None:
            return VodStatus(enabled=False, reason="not_configured")
        if not svc.enabled:
            return VodStatus(enabled=False, reason="switched_off")
        return VodStatus(enabled=True)

    @router.get("/api/vod/shows", response_model=CatalogResponse)
    async def shows(request: Request, section: Literal["vod", "vod_young"] | None = None):
        return JSONResponse(service(request).catalog(section).model_dump(),
                            headers={"cache-control": "private, max-age=15"})

    @router.get("/api/vod/shows/{show_id}", response_model=ShowDetail)
    async def show(show_id: str, request: Request):
        try:
            detail = service(request).show_detail(show_id)
        except VodNotFound:
            raise HTTPException(404, "Unknown series") from None
        return JSONResponse(detail.model_dump(), headers={"cache-control": "private, max-age=15"})

    def retrieval_error(exc: Exception) -> JSONResponse:
        if isinstance(exc, RetrievalFailed):
            code, err = (504, "retrieval_timeout") if exc.timeout else (502, "retrieval_failed")
            return JSONResponse({"error": err, "detail": str(exc), "retryable": exc.retryable},
                                status_code=code, headers=NO_STORE)
        if isinstance(exc, ProviderRateLimited):
            return JSONResponse({"error": "busy", "detail": "The source is busy", "retryable": True},
                                status_code=503, headers={**NO_STORE, "Retry-After": str(int(exc.seconds) + 1)})
        log.warning("Retrieval: %s", exc)
        return JSONResponse({"error": "busy", "detail": "The source is not reachable right now", "retryable": True},
                            status_code=503, headers={**NO_STORE, "Retry-After": "3"})

    @router.post("/api/vod/episodes/{episode_id}/play", response_model=PlayResponse)
    async def play(episode_id: str, request: Request):
        try:
            result = await service(request).play(episode_id)
        except VodNotFound:
            raise HTTPException(404, "Episode not available") from None
        except (RetrievalFailed, VodProviderError) as exc:
            return retrieval_error(exc)
        return JSONResponse(result.model_dump(), headers=NO_STORE)

    @router.get("/api/vod/jobs/{job_id}", response_model=PlayResponse)
    async def job(job_id: str, request: Request):
        """Poll an episode that is being prepared (status "preparing" from play/confirm)."""
        try:
            result = await service(request).job(job_id)
        except VodNotFound:
            raise HTTPException(404, "This request has expired, start the episode again") from None
        except (RetrievalFailed, VodProviderError) as exc:
            return retrieval_error(exc)
        return JSONResponse(result.model_dump(), headers=NO_STORE)

    @router.post("/api/vod/access/{challenge_id}/opened")
    async def access_opened(challenge_id: str, request: Request, body: AccessProof | None = None):
        try:
            return JSONResponse(await service(request).challenge_opened(challenge_id, body.proof if body else None),
                                headers=NO_STORE)
        except VodNotFound:
            raise HTTPException(404, "This link has expired") from None

    @router.post("/api/vod/access/{challenge_id}/confirm", response_model=PlayResponse)
    async def access_confirm(challenge_id: str, request: Request, body: AccessProof | None = None):
        try:
            result = await service(request).confirm(challenge_id, body.proof if body else None)
        except VodNotFound:
            raise HTTPException(404, "This step has expired, start the episode again") from None
        except (RetrievalFailed, VodProviderError) as exc:
            return retrieval_error(exc)
        except AccessPending as exc:
            return JSONResponse({"error": "access_pending", "detail": "The step isn't complete yet",
                                 "remaining_seconds": round(exc.remaining, 1)}, status_code=409, headers=NO_STORE)
        return JSONResponse(result.model_dump(), headers=NO_STORE)

    @router.get("/api/vod/posters/{show_id}")
    async def poster(show_id: str, request: Request):
        try:
            data, ctype = await service(request).poster(show_id)
        except (VodNotFound, VodProviderError):
            raise HTTPException(404, "No poster") from None
        headers = {"cache-control": "public, max-age=3600"}
        if ctype == "image/svg+xml":  # our own SVG; still forbid scripts inside it
            headers["content-security-policy"] = "default-src 'none'; style-src 'unsafe-inline'"
        return Response(data, media_type=ctype, headers=headers)

    @router.api_route("/api/vod/media/{token}", methods=["GET", "HEAD"])
    async def media(token: str, request: Request):
        svc = service(request)
        ep = None
        try:
            ep, prov = svc.episode_for_token(token)
            info = await svc.media_info(ep, prov)
        except VodNotFound:
            raise HTTPException(403, "This playback link is no longer valid") from None
        except MediaUnavailable:
            raise HTTPException(410, "This episode is no longer available") from None
        except ProviderRateLimited as exc:
            raise HTTPException(503, "Busy, try again shortly",
                                headers={"Retry-After": str(int(exc.seconds) + 1)}) from None
        except VodProviderError as exc:
            log.warning("media episode=%s error=%s", ep.id if ep else "?", exc)
            raise HTTPException(503, "The video source isn't reachable right now", headers={"Retry-After": "3"}) from None
        headers = {"accept-ranges": "bytes", "cache-control": "private, no-store", "content-type": info.mime_type}
        max_chunk = (settings.serverless_range_mb if settings.serverless else settings.max_range_chunk_mb) * 1024 * 1024
        try:
            byte_range = parse_range(request.headers.get("range"), info.size, max_chunk)
        except RangeNotSatisfiable:
            return JSONResponse({"error": "range_not_satisfiable", "detail": None}, status_code=416,
                                headers={"content-range": f"bytes */{info.size}"})
        if request.method == "HEAD":
            return Response(status_code=200, headers={**headers, "content-length": str(info.size)})
        start, end = byte_range or (0, info.size - 1)
        end = min(end, start + max_chunk - 1)
        # Fetch the first chunk before answering, so a source failure still gets a proper status.
        body = svc.open_range(ep, prov, start, end)
        try:
            first = await body.__anext__()
        except StopAsyncIteration:
            first = b""
        except MediaUnavailable:
            raise HTTPException(410, "This episode is no longer available") from None
        except ProviderRateLimited as exc:
            raise HTTPException(503, "Busy, try again shortly",
                                headers={"Retry-After": str(int(exc.seconds) + 1)}) from None
        except VodProviderError as exc:
            log.warning("media episode=%s error=%s", ep.id, exc)
            raise HTTPException(503, "The video source isn't reachable right now", headers={"Retry-After": "3"}) from None
        headers.update({"content-range": f"bytes {start}-{end}/{info.size}", "content-length": str(end - start + 1)})
        return StreamingResponse(_prepend(first, body), status_code=206, headers=headers)

    # ------------------------------------------------------------ pages
    @router.get("/vod/sponsor/{challenge_id}", include_in_schema=False)
    async def sponsor_page(challenge_id: str):
        return FileResponse(STATIC_DIR / "sponsor.html", headers={"cache-control": "no-store"})

    @router.get("/admin", include_in_schema=False)
    async def admin_page():
        return FileResponse(STATIC_DIR / "admin.html", headers={"cache-control": "no-store"})

    # ------------------------------------------------------------ admin
    def admin(request: Request, token: str | None) -> tuple[VodService, str]:
        expected = settings.admin_token.get_secret_value()
        if not expected:
            raise HTTPException(403, "Admin is disabled (set RKTV_ADMIN_TOKEN to enable)")
        if not token or not secrets.compare_digest(token, expected):
            raise HTTPException(401, "Invalid admin token")
        svc = get_service(request)
        if svc is None:
            raise HTTPException(404, "VOD is not configured")
        client = request.client.host if request.client else "?"
        return svc, f"admin@{client}"

    @router.get("/api/admin/vod")
    async def admin_overview(request: Request, x_admin_token: str | None = Header(default=None)):
        svc, _ = admin(request, x_admin_token)
        return JSONResponse(svc.overview(), headers=NO_STORE)

    @router.post("/api/admin/vod/{kind}/{item_id}/status")
    async def admin_status(kind: str, item_id: str, body: StatusChange, request: Request,
                           x_admin_token: str | None = Header(default=None)):
        svc, actor = admin(request, x_admin_token)
        if kind not in ("show", "episode") or body.status not in ("active", "hidden", "removed"):
            raise HTTPException(422, "kind must be show|episode, status active|hidden|removed")
        try:
            svc.set_status(kind, item_id, body.status, actor)
        except VodNotFound:
            raise HTTPException(404, "Unknown item") from None
        except ReadOnly:
            raise HTTPException(409, READ_ONLY) from None
        return {"ok": True}

    @router.post("/api/admin/vod/kill-switch")
    async def admin_kill(body: KillSwitch, request: Request, x_admin_token: str | None = Header(default=None)):
        svc, actor = admin(request, x_admin_token)
        try:
            svc.set_kill_switch(body.on, actor)
        except ReadOnly:
            raise HTTPException(409, READ_ONLY) from None
        return {"ok": True, "enabled": svc.enabled}

    @router.post("/api/admin/vod/revoke-links")
    async def admin_revoke(request: Request, x_admin_token: str | None = Header(default=None)):
        svc, actor = admin(request, x_admin_token)
        try:
            return {"ok": True, "epoch": svc.revoke_links(actor)}
        except ReadOnly:
            raise HTTPException(409, READ_ONLY) from None

    @router.post("/api/admin/vod/sync")
    async def admin_sync(body: SyncRequest, request: Request, x_admin_token: str | None = Header(default=None)):
        svc, actor = admin(request, x_admin_token)
        try:
            return {"ok": True, "results": await svc.sync_now(body.provider_id, actor)}
        except ReadOnly:
            raise HTTPException(409, READ_ONLY) from None

    return router
