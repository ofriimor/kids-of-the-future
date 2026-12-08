"""The VOD provider interface.

A provider turns some content source into shows, seasons and episodes
(``discover``) and serves byte ranges of an episode (``open_range``). It knows
nothing about storage, allowlists, tokens or HTTP: the sync pipeline and the
VOD service handle those. To add a source, subclass ``VodProvider``, register
it in ``app.vod.providers.REGISTRY`` and add an entry to ``config/vod.json``.

Rules every provider follows:
* Use the source's documented, supported interface, with its authentication.
* Respect rate limits (raise ``ProviderRateLimited`` with the wait instead of
  retrying in a loop).
* Never bypass advertising, DRM or access controls. If the source requires an
  interactive step, return it from ``access_step``: the viewer completes it
  themselves and ``verify_access`` checks it with the source.

Asynchronous retrieval: a source that needs time before an episode can be
streamed (a server-side job, a file being fetched or transcoded) implements
``start_retrieval`` / ``check_retrieval``. The site shows its *own* sponsor
screen meanwhile and starts the player when ``check_retrieval`` says "ready".
A source's mandatory ad belongs in ``access_step``, never in a retrieval job.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from app.config import Settings
from app.vod.config import ProviderConfig
from app.vod.models import AccessStep, DiscoveredShow, StoredEpisode, StoredShow


class VodProviderError(Exception):
    """Temporary or unknown failure; the operation may be retried."""


class ProviderRateLimited(VodProviderError):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"rate limited: retry in {seconds:.0f}s")
        self.seconds = seconds


class MediaUnavailable(VodProviderError):
    """The episode can't be served (deleted, expired, access withdrawn). No retry."""


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a source supports, as declared by its provider (shown in the admin page)."""
    official_api: bool = False         # a documented, supported interface (not a scraped UI)
    server_retrieval: bool = True      # this server may fetch the media itself
    async_retrieval: bool = False      # episodes need a preparation job (see start_retrieval)
    viewer_step: bool = False          # some episodes need a step the viewer completes themselves
    partner_ads: bool = False          # the source accepts this site's own ads instead of its own
    expiring_urls: bool = False        # the source's media references expire and must be refreshed


@dataclass
class Retrieval:
    """State of an episode's preparation job."""
    state: str  # "ready" | "pending" | "failed"
    ticket: str = ""  # the provider's job reference (opaque, short, no secrets)
    retry_after: float = 2.0  # seconds until the next check
    progress: float | None = None  # 0..1, when the source reports it
    message: str = ""
    retryable: bool = True  # for "failed": may the viewer try again?


READY = Retrieval("ready")


@dataclass
class ProviderContext:
    settings: Settings
    cache_dir: Path  # provider-private scratch space


@dataclass
class MediaInfo:
    size: int
    mime_type: str = "video/mp4"


class VodProvider(ABC):
    type: ClassVar[str] = "base"
    capabilities: ClassVar[ProviderCapabilities] = ProviderCapabilities()

    def __init__(self, config: ProviderConfig, ctx: ProviderContext) -> None:
        self.config = config
        self.ctx = ctx
        self.id = config.id

    @abstractmethod
    async def discover(self) -> list[DiscoveredShow]:
        """Every show the source currently offers, with its episodes."""

    async def media_info(self, episode: StoredEpisode) -> MediaInfo:
        """Size and type of the episode's file (prepare it first if needed)."""
        if episode.size <= 0:
            raise MediaUnavailable("Unknown file size")
        return MediaInfo(size=episode.size, mime_type=episode.mime_type)

    @abstractmethod
    def open_range(self, episode: StoredEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        """Bytes ``start..end`` (inclusive) of the episode's file."""

    async def poster(self, show: StoredShow) -> tuple[bytes, str] | None:
        """(image bytes, content type) or None."""
        return None

    async def access_step(self, episode: StoredEpisode, challenge_id: str) -> AccessStep | None:
        """The interactive step the viewer must complete first, or None."""
        return None

    async def verify_access(self, episode: StoredEpisode, challenge: dict) -> bool:
        """Has the viewer completed this challenge's step? (Called after they say so.)"""
        return True

    def direct_url(self, episode: StoredEpisode, expires: float) -> str | None:
        """A signed link the browser can fetch the video from directly (not through
        this server), or None to stream it through ``/api/vod/media``."""
        return None

    async def start_retrieval(self, episode: StoredEpisode) -> Retrieval:
        """Start preparing the episode. Default: it can be streamed right away."""
        return READY

    async def check_retrieval(self, episode: StoredEpisode, ticket: str, started_at: float) -> Retrieval:
        """Poll a job started by ``start_retrieval``. Must be cheap: it's called every few seconds."""
        return READY

    async def aclose(self) -> None:
        return None
