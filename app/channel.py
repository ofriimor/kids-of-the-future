"""ChannelService: the always-running broadcast loop.

The channel is *server-authoritative* and advances with the wall clock while
the backend process is running, whether or not anyone is watching. Viewers
join at ``now - slot.start``.

When the backend is stopped, nothing is broadcast and nothing is downloaded.
On restart (including Uvicorn ``--reload`` restarts) the saved timeline is
loaded from a small JSON state file in the temp workspace:

* if the saved current slot has not ended yet, the channel resumes mid-episode
  on the original clock (the file is re-fetched, viewers see a short standby);
* if the saved slots partly elapsed, the timeline continues at the slot that is
  scheduled for "now" (those episodes were simply not broadcast);
* if the whole saved timeline is in the past, a fresh slot starts now.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import time
from collections.abc import Callable

from app.config import Settings
from app.models import (
    SERVABLE_STATES,
    ChannelStatus,
    Episode,
    LiveResponse,
    MediaInfo,
    MediaState,
    Show,
    Slot,
    SlotView,
)
from app.providers.base import ContentProvider, load_catalog
from app.scheduler import Scheduler
from app.video_manager import VideoManager

log = logging.getLogger(__name__)

MESSAGES = {
    "standby": "מיד מתחילים…",
    "off_air_empty": "אין כרגע תוכניות לשידור",
    "off_air_errors": "תקלה בשידור, מנסים שוב בעוד רגע",
    "discovering": "מכינים את לוח השידורים…",
}


class ChannelService:
    def __init__(
        self,
        settings: Settings,
        provider: ContentProvider,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.clock = clock
        self.videos = VideoManager(provider, settings, clock)
        rng = random.Random(settings.random_seed) if settings.random_seed is not None else random.Random()
        self.scheduler = Scheduler(
            lookahead=settings.schedule_lookahead,
            rotation=settings.rotation,
            failure_cooldown=settings.failure_cooldown_seconds,
            max_consecutive_failures=settings.max_consecutive_failures,
            off_air_retry=settings.off_air_retry_seconds,
            rng=rng,
        )
        self.shows: list[Show] = []
        self.catalog_ready = False
        self._next_catalog_attempt = 0.0
        self._task: asyncio.Task | None = None
        self._discovery: asyncio.Task | None = None
        self._episodes_by_show: dict[str, list[Episode]] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- lifecycle
    async def start(self, run_loop: bool = True) -> None:
        await self.videos.start()
        await self._refresh_catalog()
        if run_loop:
            self._task = asyncio.create_task(self._loop(), name="channel-loop")

    async def stop(self) -> None:
        for task in (self._task, self._discovery):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._save_state()
        await self.videos.shutdown()
        with contextlib.suppress(Exception):
            await self.provider.aclose()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # never let one bad tick kill the channel
                log.exception("Channel tick failed")
            await asyncio.sleep(self.settings.tick_interval_seconds)

    async def _refresh_catalog(self) -> None:
        now = self.clock()
        self._next_catalog_attempt = now + self.settings.off_air_retry_seconds
        if getattr(self.provider, "incremental", False):
            await self._start_incremental()
            return
        try:
            shows, episodes = await load_catalog(self.provider, self.settings.catalog_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            log.error("Could not load catalog from provider '%s': %s", self.provider.name, exc)
            return
        self.shows = sorted(shows, key=lambda s: (s.number is None, s.number or 0, s.id))
        self.scheduler.set_catalog(episodes, {s.id: s.number for s in shows if s.number is not None})
        if episodes and not self.catalog_ready:
            self.catalog_ready = True
            self._restore_state()
        log.info("Catalog: %d show(s), %d episode(s)", len(shows), len(episodes))

    # ------------------------------------------------- incremental discovery
    @property
    def discovering(self) -> bool:
        return self._discovery is not None and not self._discovery.done()

    async def _start_incremental(self) -> None:
        """List series now; discover their episodes one by one in the background."""
        if self.discovering:
            return
        try:
            shows = await asyncio.wait_for(self.provider.list_shows(), self.settings.discovery_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            log.error("Could not load the series list from '%s': %s", self.provider.name, exc)
            return
        if not shows:
            log.error("Provider '%s' returned no series", self.provider.name)
            return
        self.shows = sorted(shows, key=lambda s: (s.number is None, s.number or 0, s.id))
        order = {s.id: s.number for s in shows if s.number is not None}
        self._episodes_by_show = {}
        self.scheduler.set_catalog([], order)
        self.scheduler.pending = {s.id for s in shows}
        log.info("Series list: %d series; discovering episodes in broadcast order", len(shows))

        saved = self._read_state()
        known = {s.id for s in self.shows}
        priority: list[str] = []
        for slot in (saved or {}).get("upcoming", []):
            sid = slot.get("episode", {}).get("show_id") if isinstance(slot, dict) else None
            if sid in known and sid not in priority:
                priority.append(sid)
        rest = [s.id for s in self.shows if s.id not in priority]
        self._discovery = asyncio.create_task(self._discover(priority, rest, saved), name="discovery")

    async def _discover(self, priority: list[str], rest: list[str], saved: dict | None) -> None:
        for sid in priority:
            await self._discover_one(sid)
        async with self._lock:
            if saved and self.scheduler.restore(saved):
                log.info("Restored channel timeline with %d slot(s)", len(self.scheduler.upcoming))
            self.catalog_ready = True
        for sid in rest:
            await self._discover_one(sid)
        total = sum(len(v) for v in self._episodes_by_show.values())
        log.info("Discovery finished: %d episode(s) in %d series", total,
                 sum(1 for v in self._episodes_by_show.values() if v))
        if total == 0:
            self._next_catalog_attempt = self.clock() + self.settings.off_air_retry_seconds

    async def _discover_one(self, show_id: str) -> None:
        try:
            eps = await asyncio.wait_for(
                self.provider.list_episodes(show_id), self.settings.discovery_timeout_seconds
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("Series %s unavailable, it will be skipped: %s", show_id, exc)
            eps = []
        async with self._lock:
            self._episodes_by_show[show_id] = eps
            all_eps = [e for v in self._episodes_by_show.values() for e in v]
            self.scheduler.set_catalog(all_eps)
            self.scheduler.pending.discard(show_id)

    # ---------------------------------------------------------- persistence
    def _read_state(self) -> dict | None:
        try:
            data = json.loads(self.settings.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Ignoring unreadable channel state: %s", exc)
            return None
        return data if isinstance(data, dict) else None

    def _restore_state(self) -> None:
        data = self._read_state()
        if data is None:
            return
        if self.scheduler.restore(data):
            log.info("Restored channel timeline with %d slot(s)", len(self.scheduler.upcoming))

    def _save_state(self) -> None:
        if not self.catalog_ready:
            return
        path = self.settings.state_file
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.scheduler.to_dict()), encoding="utf-8")
            os.replace(tmp, path)
            self.scheduler.dirty = False
        except OSError as exc:  # e.g. Windows antivirus holding the file
            log.debug("Could not save channel state yet: %s", exc)

    # ------------------------------------------------------------------ tick
    async def tick(self) -> None:
        async with self._lock:
            await self._tick()

    async def _tick(self) -> None:
        now = self.clock()
        sched = self.scheduler
        if not self.scheduler.catalog and not self.discovering and now >= self._next_catalog_attempt:
            await self._refresh_catalog()

        sched.advance(now)
        # Guard against a pathological catalog where every pick fails at once.
        for _ in range(len(sched.catalog) + 1):
            cur = sched.current
            if cur is None:
                break
            entry = self.videos.ensure(cur.episode)
            if entry.state == MediaState.FAILED:
                log.warning("Skipping %s: %s", cur.episode.id, entry.error)
                sched.mark_failed(cur.episode.id, now)
                sched.skip_current(now)
                continue
            if entry.state in SERVABLE_STATES:
                if entry.duration and not cur.on_air:
                    sched.set_duration(cur.episode.id, entry.duration)
                sched.go_on_air()
                self.videos.mark_playing(entry)
            else:
                sched.hold(now)  # standby until the file is ready (no-op once on air)
            break

        keep: set[str] = set()
        cur = sched.current
        if cur is not None:
            keep.add(cur.episode.id)
            nxt = sched.next
            if nxt is not None and cur.end - now <= self.settings.prefetch_lead_seconds:
                pre = self.videos.ensure(nxt.episode)
                if pre.state == MediaState.FAILED:
                    log.warning("Prefetch of %s failed; replacing it", nxt.episode.id)
                    sched.mark_failed(nxt.episode.id, now)
                    sched.drop_upcoming_episode(nxt.episode.id, now)
                else:
                    keep.add(nxt.episode.id)
                    if pre.state in SERVABLE_STATES and pre.duration:
                        sched.set_duration(nxt.episode.id, pre.duration)

        self.videos.release_unneeded(keep)
        await self.videos.collect_garbage()
        if sched.dirty:
            self._save_state()

    # --------------------------------------------------------------- views
    def status(self) -> ChannelStatus:
        cur = self.scheduler.current
        if cur is None:
            return "off_air"
        entry = self.videos.for_episode(cur.episode.id)
        return "on_air" if entry and entry.state in SERVABLE_STATES else "standby"

    def slot_view(self, slot: Slot, now: float, with_media: bool) -> SlotView:
        ep: Episode = slot.episode
        entry = self.videos.for_episode(ep.id)
        media = None
        if with_media and entry and entry.state in SERVABLE_STATES:
            media = MediaInfo(media_id=entry.media_id, url=f"/api/media/{entry.media_id}")
        return SlotView(
            slot_id=slot.slot_id,
            show_id=ep.show_id,
            show_title=ep.show_title,
            title=ep.title,
            season=ep.season,
            episode=ep.episode,
            duration_seconds=ep.duration_seconds,
            duration_estimated=ep.duration_estimated,
            start_time=slot.start,
            end_time=slot.end,
            offset_seconds=round(slot.offset(now), 3),
            progress=round(slot.offset(now) / ep.duration_seconds, 4),
            media_state=entry.state if entry else None,
            media=media,
        )

    def live(self) -> LiveResponse:
        now = self.clock()
        status = self.status()
        cur, nxt = self.scheduler.current, self.scheduler.next
        message = None
        if status == "standby":
            message = MESSAGES["standby"]
        elif status == "off_air":
            if self.discovering:
                message = MESSAGES["discovering"]
            else:
                message = MESSAGES["off_air_empty"] if not self.scheduler.catalog else MESSAGES["off_air_errors"]
        return LiveResponse(
            status=status,
            server_time=now,
            now=self.slot_view(cur, now, with_media=True) if cur else None,
            next=self.slot_view(nxt, now, with_media=False) if nxt else None,
            message=message,
        )

    def schedule(self) -> list[SlotView]:
        now = self.clock()
        return [self.slot_view(s, now, with_media=False) for s in self.scheduler.upcoming]

    async def restart(self) -> None:
        async with self._lock:
            now = self.clock()
            self.scheduler.restart(now)
            await self._tick()
