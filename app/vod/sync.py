"""The sync pipeline: providers -> allowlist -> SQLite.

For each enabled provider: respect its minimum interval (and any rate limit
it reported), discover with a timeout and bounded retries, keep only
allowlisted shows, then upsert. Shows and episodes the provider no longer
offers become unavailable (never deleted, so admin decisions stay). One
provider failing doesn't affect the others.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.vod.models import DiscoveredShow
from app.vod.providers.base import ProviderRateLimited, VodProvider, VodProviderError
from app.vod.store import VodStore

log = logging.getLogger("rktv.vod.sync")


@dataclass
class SyncResult:
    provider_id: str
    status: str  # ok | skipped | rate_limited | error
    detail: str = ""
    stats: dict = field(default_factory=dict)


class SyncService:
    def __init__(self, store: VodStore, providers: dict[str, VodProvider],
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.providers = providers
        self.clock = clock
        self._lock = asyncio.Lock()
        self._retry_after: dict[str, float] = {}

    async def sync(self, provider_id: str | None = None, *, force: bool = False) -> list[SyncResult]:
        async with self._lock:  # one sync at a time
            ids = [provider_id] if provider_id else list(self.providers)
            results = []
            for pid in ids:
                prov = self.providers.get(pid)
                if prov is None:
                    results.append(SyncResult(pid, "error", "unknown provider"))
                    continue
                results.append(await self._sync_one(prov, force))
            return results

    async def _sync_one(self, prov: VodProvider, force: bool) -> SyncResult:
        cfg = prov.config
        now = self.clock()
        if not force:
            if now < self._retry_after.get(prov.id, 0):
                return SyncResult(prov.id, "skipped", "waiting for the provider's rate limit")
            last = (self.store.provider_status(prov.id) or {}).get("last_attempt")
            if last and now - last < cfg.min_sync_interval_seconds:
                return SyncResult(prov.id, "skipped", "synced recently")

        attempt, error = 0, ""
        while True:
            attempt += 1
            try:
                shows = await asyncio.wait_for(prov.discover(), timeout=cfg.discover_timeout_seconds)
                break
            except ProviderRateLimited as exc:
                self._retry_after[prov.id] = self.clock() + exc.seconds
                self.store.record_provider(prov.id, attempt=now, ok=False, status="rate_limited", error=str(exc))
                log.warning("provider=%s rate_limited wait=%.0fs", prov.id, exc.seconds)
                return SyncResult(prov.id, "rate_limited", str(exc))
            except (VodProviderError, asyncio.TimeoutError, OSError) as exc:
                error = str(exc) or type(exc).__name__
                log.warning("provider=%s discover_failed attempt=%d error=%s", prov.id, attempt, error)
            except Exception as exc:  # a bug in a provider must not stop the others
                error = f"{type(exc).__name__}: {exc}"
                log.exception("provider=%s discover_crashed", prov.id)
            if attempt > cfg.retries:
                self.store.record_provider(prov.id, attempt=now, ok=False, status="error", error=error)
                return SyncResult(prov.id, "error", error)
            await asyncio.sleep(cfg.retry_backoff_seconds * attempt)

        allowed: list[DiscoveredShow] = [s for s in shows if cfg.allows(s.external_id, s.title)]
        stats = self.store.apply_discovery(prov.id, allowed, self.clock())
        stats["filtered_out"] = len(shows) - len(allowed)
        self.store.record_provider(prov.id, attempt=now, ok=True, status="ok", stats=stats)
        log.info("provider=%s synced %s", prov.id, " ".join(f"{k}={v}" for k, v in stats.items()))
        return SyncResult(prov.id, "ok", stats=stats)

    async def run_forever(self, interval_seconds: float) -> None:
        while True:
            try:
                await self.sync()
            except Exception:  # pragma: no cover - keep the loop alive
                log.exception("sync loop error")
            await asyncio.sleep(interval_seconds)
