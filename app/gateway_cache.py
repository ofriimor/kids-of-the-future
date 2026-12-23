"""Block cache for the Telegram gateway.

Video is read from Telegram in aligned 512 KB blocks. The gateway keeps
recently read blocks in memory (bounded, least recently used out first), so:

* viewers of the same episode share downloads (the live channel: everyone
  watches the same episode at nearly the same point);
* two requests for the same block at the same time cause one download
  (in-flight deduplication);
* the next block is fetched while the current one is sent (read-ahead), and
  the warm-up done during the sponsor screen isn't downloaded twice.

Failures are never cached; a cancelled viewer doesn't cancel a download that
another viewer is waiting for.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable

from app.catalog import CatalogEpisode
from app.providers.base import ProviderError
from app.telegram_stream import BLOCK, TelegramStreamer, _ReferenceExpired


class BlockCache:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._blocks: OrderedDict[tuple, bytes] = OrderedDict()
        self._inflight: dict[tuple, asyncio.Task] = {}
        self.size = 0
        self.hits = self.misses = self.shared = 0

    def _store(self, key: tuple, data: bytes) -> None:
        if self.max_bytes <= 0 or len(data) > self.max_bytes:
            return
        old = self._blocks.pop(key, None)
        if old is not None:
            self.size -= len(old)
        self._blocks[key] = data
        self.size += len(data)
        while self.size > self.max_bytes:
            _, dropped = self._blocks.popitem(last=False)
            self.size -= len(dropped)

    def start(self, key: tuple, loader: Callable[[], Awaitable[bytes]]) -> asyncio.Task | None:
        """Make sure the block is being fetched (or is cached). Returns the task, if any."""
        if key in self._blocks:
            return None
        task = self._inflight.get(key)
        if task is None:
            async def run() -> bytes:
                try:
                    data = await loader()
                    self._store(key, data)
                    return data
                finally:
                    self._inflight.pop(key, None)

            task = asyncio.create_task(run())
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # read-ahead nobody awaits
            self._inflight[key] = task
        return task

    async def get(self, key: tuple, loader: Callable[[], Awaitable[bytes]]) -> bytes:
        data = self._blocks.get(key)
        if data is not None:
            self._blocks.move_to_end(key)
            self.hits += 1
            return data
        if key in self._inflight:
            self.shared += 1
        else:
            self.misses += 1
        task = self.start(key, loader)
        # shield: a viewer who leaves doesn't cancel a download others may be waiting for
        return await asyncio.shield(task) if task is not None else self._blocks[key]

    def stats(self) -> dict:
        return {"cache_mb": round(self.size / 1048576, 1), "cache_limit_mb": round(self.max_bytes / 1048576),
                "blocks": len(self._blocks), "hits": self.hits, "misses": self.misses, "shared": self.shared,
                "inflight": len(self._inflight)}


MAX_SHORT_WAIT = 10  # seconds: Telegram's "wait N s" up to this is waited out, longer ones fail
FLOOD_RETRIES = 4
BULK_WINDOW = 3  # blocks a bulk read (the converter) fetches at once


class CachingStreamer(TelegramStreamer):
    """TelegramStreamer that reads through a BlockCache, one block ahead.

    Telegram limits how fast one login may download. At most ``parallel`` block
    downloads run at once, and when Telegram asks to wait (FloodWait) every
    download pauses until then and retries, instead of failing the viewer.
    """

    def __init__(self, settings, catalog, cache: BlockCache, parallel: int = 6) -> None:
        super().__init__(settings, catalog)
        self.cache = cache
        self._parallel = asyncio.Semaphore(parallel)
        self._resume_at = 0.0  # loop time before which nobody asks Telegram for blocks
        self.flood_waits = 0

    async def _download_block(self, gw, msg, ep: CatalogEpisode, index: int) -> bytes:
        from telethon import errors

        loop = asyncio.get_running_loop()
        for attempt in range(FLOOD_RETRIES + 1):
            delay = self._resume_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            async with self._parallel:
                try:
                    return await self._fetch_block(gw, msg, ep, index)
                except errors.FloodWaitError as exc:
                    self.flood_waits += 1
                    if exc.seconds > MAX_SHORT_WAIT or attempt == FLOOD_RETRIES:
                        raise ProviderError(f"Telegram rate limit: wait {exc.seconds}s") from None
                    self._resume_at = max(self._resume_at, loop.time() + exc.seconds + 0.25)
        raise ProviderError("Telegram rate limit")  # pragma: no cover

    async def _fetch_block(self, gw, msg, ep: CatalogEpisode, index: int) -> bytes:
        from telethon import errors

        it = gw.client.iter_download(msg.document, offset=index * BLOCK, request_size=BLOCK, limit=1,
                                     file_size=ep.size)
        try:
            async for chunk in it:
                return bytes(chunk)
            return b""
        except errors.FileReferenceExpiredError:
            raise _ReferenceExpired() from None
        except errors.FloodWaitError:
            raise
        except errors.RPCError as exc:
            raise ProviderError(f"Telegram error: {type(exc).__name__}") from None
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            raise ProviderError(f"Telegram connection problem: {type(exc).__name__}") from None
        finally:
            with contextlib.suppress(Exception):
                await it.close()

    def _loader(self, gw, msg, ep: CatalogEpisode, index: int):
        return lambda: self._download_block(gw, msg, ep, index)

    async def _iter_range(self, msg, ep: CatalogEpisode, start: int, end: int, cache: bool = True
                          ) -> AsyncIterator[bytes]:
        gw = await self._connected()
        first, last = start // BLOCK, end // BLOCK
        if not cache:
            async for piece in self._iter_bulk(gw, msg, ep, start, end):
                yield piece
            return
        for index in range(first, last + 1):
            key = (ep.doc_id, index)
            if index + 1 <= last or index + 1 < -(-ep.size // BLOCK):  # read ahead (also past this response)
                self.cache.start((ep.doc_id, index + 1), self._loader(gw, msg, ep, index + 1))
            data = await self.cache.get(key, self._loader(gw, msg, ep, index))
            base = index * BLOCK
            lo, hi = max(start, base) - base, min(end + 1, base + len(data)) - base
            if hi <= lo:
                break
            yield data[lo:hi]

    async def _iter_bulk(self, gw, msg, ep: CatalogEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        """A bulk read (the converter): BULK_WINDOW blocks at a time, none kept in the viewers' cache.

        Its downloads share the ``parallel`` limit with viewers, so it can't crowd them out.
        """
        first, last = start // BLOCK, end // BLOCK
        tasks: dict[int, asyncio.Task] = {}

        def fetch(i: int) -> asyncio.Task:
            cached = self.cache._blocks.get((ep.doc_id, i))
            if cached is not None:
                fut = asyncio.get_running_loop().create_future()
                fut.set_result(cached)
                return fut
            return asyncio.create_task(self._download_block(gw, msg, ep, i))

        try:
            for index in range(first, last + 1):
                for i in range(index, min(last, index + BULK_WINDOW - 1) + 1):
                    if i not in tasks:
                        tasks[i] = fetch(i)
                data = await tasks.pop(index)
                base = index * BLOCK
                lo, hi = max(start, base) - base, min(end + 1, base + len(data)) - base
                if hi <= lo:
                    break
                yield data[lo:hi]
        finally:
            for t in tasks.values():
                t.cancel()

    async def warm(self, ep: CatalogEpisode, blocks: int = 2) -> None:
        """Fetch the start of an episode into the cache (during the sponsor screen)."""
        msg = await self._message(ep)
        gw = await self._connected()
        tasks = [self.cache.start((ep.doc_id, i), self._loader(gw, msg, ep, i))
                 for i in range(min(blocks, -(-ep.size // BLOCK)))]
        await asyncio.gather(*(t for t in tasks if t is not None), return_exceptions=True)
