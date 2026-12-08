"""Reach Telegram through the gateway (``app.gateway``) instead of directly.

Used on Vercel: serverless instances never open a Telegram connection
themselves. Each one has its own network address, and Telegram ends a login
that is used from two addresses at once (AuthKeyDuplicatedError). The gateway
is the single owner of the login; this client asks it for byte ranges over
HTTPS with a shared secret.

Same interface as ``app.telegram_stream.TelegramStreamer``: ``configured``,
``open_range`` (fails before returning, so the caller can still send an error
status) and ``check``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import httpx

from app.catalog import Catalog, CatalogEpisode
from app.config import Settings
from app.providers.base import EpisodeUnavailable, ProviderError

log = logging.getLogger(__name__)

MSG_NO_GATEWAY = "Telegram is reached through a gateway on this host, and none is configured (RKTV_TELEGRAM_GATEWAY_URL)"


class RemoteStreamer:
    def __init__(self, settings: Settings, catalog: Catalog | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.catalog = catalog
        self.base = settings.telegram_gateway_url.rstrip("/")
        self._token = settings.telegram_gateway_token.get_secret_value()
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def configured(self) -> bool:
        return bool(self.base and len(self._token) >= 32)

    def _http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:  # a client belongs to one event loop
            self._client = httpx.AsyncClient(
                base_url=self.base, transport=self._transport,
                headers={"authorization": f"Bearer {self._token}"},
                timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False,
            )
            self._loop = loop
        return self._client

    async def open_range(self, ep: CatalogEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        if not self.configured:
            raise ProviderError(MSG_NO_GATEWAY)
        params = {"id": ep.id, "show_id": ep.show_id, "message_id": ep.message_id, "doc_id": ep.doc_id,
                  "size": ep.size, "start": start, "end": end}
        client = self._http()
        try:
            resp = await client.send(client.build_request("GET", "/v1/range", params=params), stream=True)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Telegram gateway not reachable: {type(exc).__name__}") from None
        if resp.status_code != 200:
            await resp.aclose()
            if resp.status_code == 404:
                raise EpisodeUnavailable("The bot no longer offers this episode")
            raise ProviderError(f"Telegram gateway answered {resp.status_code}")
        chunks = resp.aiter_bytes()
        try:
            first = await chunks.__anext__()
        except StopAsyncIteration:
            await resp.aclose()
            return _empty()
        except httpx.HTTPError as exc:
            await resp.aclose()
            raise ProviderError(f"Telegram gateway stream failed: {type(exc).__name__}") from None
        return _relay(first, chunks, resp)

    async def prefetch(self, ep: CatalogEpisode) -> None:
        """Ask the gateway to start reading the episode (best effort, returns quickly)."""
        if not self.configured:
            return
        params = {"id": ep.id, "show_id": ep.show_id, "message_id": ep.message_id, "doc_id": ep.doc_id,
                  "size": ep.size}
        try:
            await self._http().post("/v1/prefetch", params=params, timeout=3.0)
        except httpx.HTTPError:
            pass

    async def check(self) -> str:
        """"ok", or why Telegram can't be reached (for /health?telegram=1)."""
        if not self.configured:
            return MSG_NO_GATEWAY
        try:
            r = await self._http().get("/v1/health", timeout=25.0)
        except httpx.HTTPError as exc:
            return f"Telegram gateway not reachable: {type(exc).__name__}"
        if r.status_code != 200:
            return f"Telegram gateway answered {r.status_code}"
        return str(r.json().get("telegram", "unknown"))


async def _empty() -> AsyncIterator[bytes]:
    return
    yield  # pragma: no cover


async def _relay(first: bytes, rest: AsyncIterator[bytes], resp: httpx.Response) -> AsyncIterator[bytes]:
    try:
        yield first
        async for chunk in rest:
            yield chunk
    except httpx.HTTPError as exc:
        log.warning("Gateway stream broke: %s", type(exc).__name__)
        raise  # abort the response: the browser retries the range
    finally:
        await resp.aclose()
