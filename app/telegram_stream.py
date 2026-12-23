"""Stream byte ranges of an episode straight from Telegram (serverless mode).

Nothing is written to disk. For every HTTP Range request the server asks
Telegram for just the 512 KB blocks that cover that range and passes the
bytes on, so each request finishes in a few seconds, within Vercel's
function time limit.

The Telegram connection is kept in module state and reused while the
serverless instance stays alive, so most requests skip the connect step.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator

from app.catalog import Catalog, CatalogEpisode
from app.config import Settings
from app.providers.base import EpisodeUnavailable, ProviderError
from app.providers.telegram_provider import TelegramProvider, TelethonGateway

log = logging.getLogger(__name__)

BLOCK = 512 * 1024  # Telegram's largest download request; ranges are aligned to it
MESSAGE_TTL = 30 * 60  # re-read the message after this long (file references expire)


_SHARED: "TelegramStreamer | None" = None


def shared_streamer(settings: Settings, catalog: Catalog):
    """One streamer per process, for the live channel and VOD.

    Serverless (Vercel): always through the Telegram gateway (``app.gateway``),
    never a direct connection. Many instances sharing one login from different
    addresses make Telegram end it (AuthKeyDuplicatedError).
    """
    global _SHARED
    if _SHARED is None:
        if settings.telegram_gateway_url or (settings.serverless and not settings.telegram_direct_on_serverless):
            from app.telegram_remote import RemoteStreamer

            _SHARED = RemoteStreamer(settings, catalog)
        else:
            _SHARED = TelegramStreamer(settings, catalog)
    return _SHARED


class TelegramStreamer:
    def __init__(self, settings: Settings, catalog: Catalog) -> None:
        self.settings = settings
        self.catalog = catalog
        self._gateway: TelethonGateway | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connect_lock: asyncio.Lock | None = None
        self._rediscover_lock: asyncio.Lock | None = None
        self._messages: dict[str, tuple[object, float]] = {}  # episode id -> (message, fetched at)
        self._message_ids: dict[str, int] = {}  # episode id -> newer message id (after rediscovery)

    @property
    def configured(self) -> bool:
        s = self.settings
        has_login = bool(s.telegram_session_string.get_secret_value().strip()) or s.telegram_session.exists()
        return bool(s.telegram_api_id and s.telegram_api_hash.get_secret_value() and s.telegram_bot and has_login)

    # ------------------------------------------------------------ connection
    async def _connected(self) -> TelethonGateway:
        loop = asyncio.get_running_loop()
        if self._gateway is None or self._loop is not loop:
            # A Telethon client belongs to one event loop: start fresh if it changed.
            self._gateway = TelethonGateway(self.settings)
            self._loop = loop
            self._connect_lock = asyncio.Lock()
            self._rediscover_lock = asyncio.Lock()
            self._messages.clear()
        async with self._connect_lock:
            await self._gateway.start()
        return self._gateway

    async def _message(self, ep: CatalogEpisode, *, refresh: bool = False):
        cached = self._messages.get(ep.id)
        if cached and not refresh and time.monotonic() - cached[1] < MESSAGE_TTL:
            return cached[0]
        gw = await self._connected()
        msg_id = self._message_ids.get(ep.id, ep.message_id)
        msg = await gw._guard(gw.client.get_messages(gw.bot, ids=msg_id))
        if not _is_episode(msg, ep):
            msg = await self._rediscover(gw, ep)
        self._messages[ep.id] = (msg, time.monotonic())
        return msg

    async def _rediscover(self, gw: TelethonGateway, ep: CatalogEpisode):
        """The bot's message is gone: ask the bot for the series again."""
        async with self._rediscover_lock:
            if ep.id in self._message_ids:  # another request already did it
                msg = await gw._guard(gw.client.get_messages(gw.bot, ids=self._message_ids[ep.id]))
                if _is_episode(msg, ep):
                    return msg
            log.info("Episode %s: message missing, asking the bot for the series again", ep.id)
            provider = TelegramProvider(self.settings, gateway=gw)
            provider._shows = {s.id: s for s in self.catalog.shows}
            await provider.list_episodes(ep.show_id)
            ref = provider.episode_ref(ep.id)
            if ref is None:
                raise EpisodeUnavailable("The bot no longer offers this episode")
            self._message_ids[ep.id] = ref[0]
            msg = await gw._guard(gw.client.get_messages(gw.bot, ids=ref[0]))
            if not _is_episode(msg, ep):
                raise EpisodeUnavailable("The bot no longer offers this episode")
            return msg

    # ------------------------------------------------------------ streaming
    async def open_range(self, ep: CatalogEpisode, start: int, end: int, *, cache: bool = True
                         ) -> AsyncIterator[bytes]:
        """Bytes ``start..end`` (inclusive) of the episode.

        ``cache=False``: a bulk read (the converter) that mustn't push viewers' blocks out of a cache.

        Fails *before* returning (so the caller can still send an error status)
        if the episode can't be reached; the first block is already fetched.
        """
        for attempt in (1, 2):
            msg = await self._message(ep, refresh=attempt == 2)
            chunks = self._iter_range(msg, ep, start, end, cache)
            try:
                first = await chunks.__anext__()
            except StopAsyncIteration:
                return _empty()
            except _ReferenceExpired:
                await chunks.aclose()
                if attempt == 2:
                    raise ProviderError("Telegram file reference keeps expiring") from None
                continue
            return _prepend(first, chunks)
        raise AssertionError("unreachable")

    async def _iter_range(self, msg, ep: CatalogEpisode, start: int, end: int, cache: bool = True
                          ) -> AsyncIterator[bytes]:
        gw = await self._connected()
        async for chunk in iter_document_range(gw.client, msg.document, ep.size, start, end):
            yield chunk


async def iter_document_range(client, document, size: int, start: int, end: int) -> AsyncIterator[bytes]:
    """Bytes ``start..end`` (inclusive) of a Telegram document, via aligned 512 KB requests."""
    from telethon import errors

    aligned = start - start % BLOCK
    pos = aligned
    it = client.iter_download(document, offset=aligned, request_size=BLOCK, file_size=size)
    try:
        async for chunk in it:
            chunk_start, pos = pos, pos + len(chunk)
            lo, hi = max(start, chunk_start), min(end + 1, pos)
            if hi > lo:
                yield bytes(chunk[lo - chunk_start : hi - chunk_start])
            if pos > end or not chunk:
                break
    except errors.FileReferenceExpiredError:
        raise _ReferenceExpired() from None
    except errors.FloodWaitError as exc:
        raise ProviderError(f"Telegram rate limit: wait {exc.seconds}s") from None
    except errors.RPCError as exc:
        raise ProviderError(f"Telegram error: {type(exc).__name__}") from None
    except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
        raise ProviderError(f"Telegram connection problem: {type(exc).__name__}") from None
    finally:
        with contextlib.suppress(Exception):
            await it.close()


class _ReferenceExpired(Exception):
    pass


def _is_episode(msg, ep: CatalogEpisode) -> bool:
    doc = getattr(msg, "document", None) if msg is not None else None
    return doc is not None and doc.id == ep.doc_id


async def _empty() -> AsyncIterator[bytes]:
    return
    yield  # pragma: no cover


async def _prepend(first: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    try:
        yield first
        async for chunk in rest:
            yield chunk
    finally:
        await rest.aclose()
