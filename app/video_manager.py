"""VideoManager: owns every temporary video file.

Lifecycle of one media entry::

    QUEUED -> DOWNLOADING -> READY -> PLAYING -> FINISHED -> DELETING -> DELETED
                    \\-> FAILED (after bounded retries)

Guarantees
* Atomic downloads: providers write ``<media_id>.part``; only after the file is
  verified (non-empty, size limit, MP4 signature) is it renamed to
  ``<media_id>.mp4`` with ``os.replace`` (atomic on the same volume). Partial
  files are never served.
* Media is addressed by a random opaque id; filesystem paths are never derived
  from user input.
* Reader counting: every HTTP media response acquires the entry before it is
  built and releases it only when the ASGI response has *actually finished*
  sending (or the client disconnected), not when a ``with`` block exits.
  A file is deleted only when it is FINISHED, has zero readers and its grace
  period has passed.
* Bounded concurrency (semaphore), bounded retries, per-download timeout,
  per-file size limit and a workspace disk budget.
* Windows: a file that cannot be deleted yet (still open somewhere) stays in
  FINISHED and deletion is retried on the next garbage-collection pass.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import logging
import os
import secrets
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.cleanup import clean_media_dir, dir_size, media_files, prepare_workspace, safe_unlink
from app.config import Settings
from app.mp4info import mp4_duration
from app.models import SERVABLE_STATES, Episode, MediaState
from app.providers.base import ContentProvider, EpisodeUnavailable

log = logging.getLogger(__name__)

MP4_SIGNATURE_OFFSET = 4
MP4_SIGNATURE = b"ftyp"


class MediaNotFound(Exception):
    pass


class MediaNotReady(Exception):
    pass


class MediaBusy(Exception):
    pass


class DownloadError(Exception):
    pass


@dataclass(eq=False)
class MediaEntry:
    media_id: str
    episode: Episode
    path: Path
    part_path: Path
    state: MediaState = MediaState.QUEUED
    size: int = 0
    attempts: int = 0
    error: str | None = None
    readers: int = 0
    duration: float | None = None  # measured from the file once downloaded
    finished_at: float | None = None
    task: asyncio.Task | None = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


class VideoManager:
    def __init__(self, provider: ContentProvider, settings: Settings, clock: Callable[[], float] = time.time) -> None:
        self.provider = provider
        self.settings = settings
        self.clock = clock
        self.media_dir: Path = settings.media_dir
        self._entries: dict[str, MediaEntry] = {}
        self._by_episode: dict[str, str] = {}
        self._sem: asyncio.Semaphore | None = None
        self._started = False

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.media_dir = prepare_workspace(self.settings.workspace_dir)
        deleted, locked = clean_media_dir(self.media_dir)
        if deleted or locked:
            log.info("Startup cleanup: removed %d stale file(s), %d still locked", deleted, locked)
        self._sem = asyncio.Semaphore(self.settings.max_concurrent_downloads)
        self._started = True
        atexit.register(self._last_chance_cleanup)

    async def shutdown(self) -> None:
        tasks = [e.task for e in self._entries.values() if e.task and not e.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Give in-flight responses a moment to close their file handles (Windows).
        for _ in range(10):
            _, locked = clean_media_dir(self.media_dir)
            if not locked:
                break
            await asyncio.sleep(0.2)
        self._entries.clear()
        self._by_episode.clear()
        with contextlib.suppress(Exception):
            atexit.unregister(self._last_chance_cleanup)

    def _last_chance_cleanup(self) -> None:  # pragma: no cover - runs at interpreter exit
        with contextlib.suppress(Exception):
            clean_media_dir(self.media_dir)

    # ---------------------------------------------------------------- queries
    def get(self, media_id: str) -> MediaEntry | None:
        return self._entries.get(media_id)

    def for_episode(self, episode_id: str) -> MediaEntry | None:
        mid = self._by_episode.get(episode_id)
        return self._entries.get(mid) if mid else None

    def entries(self) -> list[MediaEntry]:
        return list(self._entries.values())

    def state_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for e in self._entries.values():
            counts[e.state.value] = counts.get(e.state.value, 0) + 1
        return counts

    def workspace_bytes(self) -> int:
        return dir_size(self.media_dir)

    # ------------------------------------------------------------- downloads
    def ensure(self, episode: Episode) -> MediaEntry:
        """Return the live entry for ``episode``, starting a download if needed."""
        assert self._started, "VideoManager.start() was not called"
        existing = self.for_episode(episode.id)
        if existing and existing.state not in (MediaState.DELETING, MediaState.DELETED):
            if existing.state == MediaState.FINISHED:
                # Still on disk and needed again (e.g. schedule changed): reuse it.
                existing.state = MediaState.READY
                existing.finished_at = None
            return existing
        media_id = secrets.token_urlsafe(18)
        entry = MediaEntry(
            media_id=media_id,
            episode=episode,
            path=self.media_dir / f"{media_id}.mp4",
            part_path=self.media_dir / f"{media_id}.part",
        )
        self._entries[media_id] = entry
        self._by_episode[episode.id] = media_id
        entry.task = asyncio.create_task(self._run_download(entry), name=f"download-{episode.id}")
        return entry

    async def wait_done(self, entry: MediaEntry, timeout: float | None = None) -> MediaState:
        await asyncio.wait_for(entry.done_event.wait(), timeout)
        return entry.state

    async def _run_download(self, entry: MediaEntry) -> None:
        assert self._sem is not None
        s = self.settings
        try:
            async with self._sem:
                for attempt in range(1, s.download_retries + 2):
                    entry.attempts = attempt
                    entry.state = MediaState.DOWNLOADING
                    try:
                        await self._download_once(entry)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - every failure is handled the same way
                        safe_unlink(entry.part_path)
                        entry.error = f"{type(exc).__name__}: {exc}"[:300]
                        log.warning("Download of %s failed (attempt %d): %s", entry.episode.id, attempt, entry.error)
                        if isinstance(exc, EpisodeUnavailable) or attempt > s.download_retries:
                            break
                        await asyncio.sleep(min(s.retry_backoff_seconds * attempt, 30))
                        continue
                    entry.state = MediaState.READY
                    entry.error = None
                    log.info("Episode %s ready (%.1f MB)", entry.episode.id, entry.size / 1e6)
                    return
                entry.state = MediaState.FAILED
        except asyncio.CancelledError:
            safe_unlink(entry.part_path)
            if entry.state != MediaState.READY:
                entry.state = MediaState.DELETED
            raise
        finally:
            entry.done_event.set()

    async def _wait_for_budget(self, deadline: float) -> None:
        s = self.settings
        loop = asyncio.get_running_loop()
        while True:
            used = self.workspace_bytes()
            try:
                free = shutil.disk_usage(self.media_dir).free
            except OSError:
                free = s.max_file_bytes + s.min_free_disk_mb * 1024 * 1024
            if used + s.max_file_bytes <= s.max_workspace_bytes and free - s.max_file_bytes >= s.min_free_disk_mb * 1024 * 1024:
                return
            if loop.time() > deadline:
                raise DownloadError("Not enough disk budget for a new download")
            await asyncio.sleep(1.0)

    async def _download_once(self, entry: MediaEntry) -> None:
        s = self.settings
        loop = asyncio.get_running_loop()
        deadline = loop.time() + s.download_timeout_seconds
        await self._wait_for_budget(deadline)
        safe_unlink(entry.part_path)
        fetch = asyncio.create_task(
            self.provider.fetch_episode(entry.episode.id, entry.part_path, max_bytes=s.max_file_bytes)
        )
        try:
            while True:
                done, _ = await asyncio.wait({fetch}, timeout=0.25)
                if done:
                    fetch.result()
                    break
                with contextlib.suppress(OSError):
                    if entry.part_path.exists() and os.path.getsize(entry.part_path) > s.max_file_bytes:
                        raise DownloadError("File exceeds the maximum size")
                if loop.time() > deadline:
                    raise DownloadError(f"Download timed out after {s.download_timeout_seconds:.0f}s")
        finally:
            if not fetch.done():
                fetch.cancel()
                await asyncio.gather(fetch, return_exceptions=True)

        size = os.path.getsize(entry.part_path) if entry.part_path.exists() else 0
        if size <= 0:
            raise DownloadError("Provider produced no data")
        if size > s.max_file_bytes:
            raise DownloadError("File exceeds the maximum size")
        with open(entry.part_path, "rb") as fh:
            head = fh.read(12)
        if head[MP4_SIGNATURE_OFFSET : MP4_SIGNATURE_OFFSET + 4] != MP4_SIGNATURE:
            raise DownloadError("Downloaded file is not an MP4")
        os.replace(entry.part_path, entry.path)  # atomic publish
        entry.size = size
        entry.duration = await asyncio.to_thread(mp4_duration, entry.path)

    # -------------------------------------------------------------- playback
    def mark_playing(self, entry: MediaEntry) -> None:
        if entry.state == MediaState.READY:
            entry.state = MediaState.PLAYING

    def acquire(self, media_id: str) -> MediaEntry:
        """Register an HTTP reader. Raises if the media cannot be served."""
        entry = self._entries.get(media_id)
        if entry is None or entry.state in (MediaState.DELETING, MediaState.DELETED, MediaState.FAILED):
            raise MediaNotFound(media_id)
        if entry.state == MediaState.FINISHED:
            # Lagging viewers may finish the last bytes during the grace period only.
            if entry.finished_at is None or self.clock() - entry.finished_at >= self.settings.delete_grace_seconds:
                raise MediaNotFound(media_id)
        elif entry.state not in SERVABLE_STATES:
            raise MediaNotReady(media_id)
        if entry.readers >= self.settings.max_readers_per_media:
            raise MediaBusy(media_id)
        entry.readers += 1
        return entry

    def release(self, entry: MediaEntry) -> None:
        entry.readers = max(0, entry.readers - 1)

    # --------------------------------------------------------------- cleanup
    def release_unneeded(self, keep_episode_ids: set[str]) -> None:
        """Cancel prefetches and retire files for episodes no longer in the window."""
        now = self.clock()
        for entry in list(self._entries.values()):
            if entry.episode.id in keep_episode_ids:
                continue
            if entry.state in (MediaState.QUEUED, MediaState.DOWNLOADING):
                if entry.task and not entry.task.done():
                    log.info("Cancelling unused prefetch of %s", entry.episode.id)
                    entry.task.cancel()
                self._forget(entry)
            elif entry.state in SERVABLE_STATES:
                entry.state = MediaState.FINISHED
                entry.finished_at = now
            elif entry.state in (MediaState.FAILED, MediaState.DELETED):
                self._forget(entry)

    def _forget(self, entry: MediaEntry) -> None:
        self._entries.pop(entry.media_id, None)
        if self._by_episode.get(entry.episode.id) == entry.media_id:
            self._by_episode.pop(entry.episode.id, None)

    async def collect_garbage(self) -> None:
        now = self.clock()
        grace = self.settings.delete_grace_seconds
        for entry in list(self._entries.values()):
            if entry.state != MediaState.FINISHED or entry.readers > 0:
                continue
            if entry.finished_at is not None and now - entry.finished_at < grace:
                continue
            entry.state = MediaState.DELETING
            if safe_unlink(entry.path):
                entry.state = MediaState.DELETED
                self._forget(entry)
                log.info("Deleted temporary file for %s", entry.episode.id)
            else:
                entry.state = MediaState.FINISHED  # Windows lock: retry next pass
        # Orphans: files on disk that no live entry owns (e.g. a cancelled
        # download whose .part could not be removed immediately on Windows).
        owned_ids = set(self._entries)
        for p in media_files(self.media_dir):
            if p.name.split(".", 1)[0] not in owned_ids:
                safe_unlink(p)
