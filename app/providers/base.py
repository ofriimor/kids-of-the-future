"""Content provider interface.

A provider knows *what* can be broadcast (shows and episodes) and how to place
one episode's MP4 bytes at a destination path. It knows nothing about the
schedule, temporary-file lifecycle or HTTP serving; the VideoManager owns that.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from pathlib import Path

from app.models import Episode, Show

log = logging.getLogger(__name__)


class ProviderError(Exception):
    """A temporary or unknown provider failure. The download may be retried."""


class EpisodeUnavailable(ProviderError):
    """The episode cannot be fetched now (permanent for this attempt). No retries."""


class ContentProvider(ABC):
    name: str = "base"
    # True: the channel loads list_shows() first and then discovers each show's
    # episodes one by one in broadcast order (slow sources such as Telegram).
    incremental: bool = False

    @abstractmethod
    async def list_shows(self) -> list[Show]:
        ...

    @abstractmethod
    async def list_episodes(self, show_id: str) -> list[Episode]:
        ...

    @abstractmethod
    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        """Write the episode as a browser-compatible MP4 to ``destination``.

        ``destination`` is a temporary ``.part`` path inside the workspace; the
        VideoManager atomically renames it once the download is verified. The
        provider must not write more than ``max_bytes`` and must clean up any
        child processes if the coroutine is cancelled.
        """

    async def aclose(self) -> None:  # pragma: no cover - default no-op
        return None


async def load_catalog(provider: ContentProvider, timeout: float) -> tuple[list[Show], list[Episode]]:
    """Fetch all shows and episodes. Shows whose episode listing fails are skipped."""

    async def _load() -> tuple[list[Show], list[Episode]]:
        shows = await provider.list_shows()
        episodes: list[Episode] = []
        good_shows: list[Show] = []
        for show in shows:
            try:
                eps = await provider.list_episodes(show.id)
            except ProviderError as exc:
                log.warning("Skipping show %s: %s", show.id, exc)
                continue
            if eps:
                good_shows.append(show)
                episodes.extend(eps)
        return good_shows, episodes

    return await asyncio.wait_for(_load(), timeout=timeout)
