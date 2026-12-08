"""Channel catalog provider: the live channel's own episodes, on demand.

Reads the catalog the live channel already uses (``config/catalog.json``,
built by ``python -m scripts.build_catalog``) and streams each episode from
Telegram exactly like the live channel does (``app.telegram_stream``). It
doesn't contact any new source: it offers on demand what the channel
already airs.

Options:
  path   catalog file (default: the ``catalog_file`` setting)
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import BaseModel, SecretStr

from app.catalog import Catalog, CatalogEpisode, load_catalog_file
from app.providers.base import EpisodeUnavailable, ProviderError
from app.telegram_stream import TelegramStreamer, shared_streamer
from app.vod.models import DiscoveredEpisode, DiscoveredShow, StoredEpisode
from app.vod.providers.base import (
    READY,
    MediaInfo,
    MediaUnavailable,
    ProviderCapabilities,
    Retrieval,
    VodProvider,
    VodProviderError,
)


class ChannelCatalogOptions(BaseModel):
    path: str | None = None


def _memory_login(settings):
    """Local mode: copy the session *file* into an in-memory session.

    The live channel may have the same file open; two clients writing one
    SQLite session file can lock each other out.
    """
    if settings.telegram_session_string.get_secret_value().strip() or not settings.telegram_session.exists():
        return settings
    try:
        from telethon.sessions import SQLiteSession, StringSession

        name = str(settings.telegram_session)
        name = name[: -len(".session")] if name.endswith(".session") else name
        session = SQLiteSession(name)
        try:
            string = StringSession.save(session)
        finally:
            session.close()
    except Exception:  # fall back to the file
        return settings
    return settings.model_copy(update={"telegram_session_string": SecretStr(string)})


class ChannelCatalogProvider(VodProvider):
    type = "channel_catalog"
    # A user login talking to a bot: Telegram's official MTProto API, but the bot has no documented API of its own.
    capabilities = ProviderCapabilities(official_api=False, server_retrieval=True, expiring_urls=True)

    def __init__(self, config, ctx, *, streamer: TelegramStreamer | None = None) -> None:
        super().__init__(config, ctx)
        self.opts = ChannelCatalogOptions(**config.options)
        self._streamer = streamer
        self._catalog: Catalog | None = None
        self._episodes: dict[str, CatalogEpisode] = {}

    def _path(self) -> Path:
        return Path(self.opts.path) if self.opts.path else self.ctx.settings.catalog_file

    def _load(self) -> Catalog:
        catalog = load_catalog_file(self._path())
        if catalog is None:
            raise VodProviderError(f"No catalog at {self._path()} (run python -m scripts.build_catalog)")
        self._catalog = catalog
        self._episodes = {e.id: e for e in catalog.episodes if e.playable}
        return catalog

    @property
    def streamer(self) -> TelegramStreamer:
        if self._streamer is None:
            catalog = self._catalog or self._load()
            settings = self.ctx.settings
            # Serverless: share the live channel's connection. Local: a separate, in-memory login.
            self._streamer = (shared_streamer(settings, catalog) if settings.serverless
                              else TelegramStreamer(_memory_login(settings), catalog))
        return self._streamer

    async def discover(self) -> list[DiscoveredShow]:
        catalog = self._load()
        by_show: dict[str, list[CatalogEpisode]] = {}
        for ep in self._episodes.values():
            by_show.setdefault(ep.show_id, []).append(ep)
        shows = []
        for show in catalog.shows:
            eps = sorted(by_show.get(show.id, []), key=lambda e: (e.season, e.episode))
            if not eps:
                continue
            shows.append(DiscoveredShow(
                external_id=show.id,
                title=show.title,
                description=show.description,
                color=show.color,
                sort_key=f"{show.number:07d}" if show.number is not None else show.title,
                episodes=[DiscoveredEpisode(
                    external_id=e.id, season=e.season, number=e.episode,
                    title=e.title or f"פרק {e.episode}",
                    duration_seconds=e.duration_seconds, size=e.size,
                    mime_type=e.mime_type or "video/mp4",
                ) for e in eps],
            ))
        return shows

    def _episode(self, episode: StoredEpisode) -> CatalogEpisode:
        ep = self._episodes.get(episode.external_id)
        if ep is None:
            self._load()
            ep = self._episodes.get(episode.external_id)
        if ep is None:
            raise MediaUnavailable("No longer in the channel catalog")
        return ep

    def direct_url(self, episode: StoredEpisode, expires: float) -> str | None:
        from app.media_links import direct_url

        ep = self._episodes.get(episode.external_id) or (self._load() and self._episodes.get(episode.external_id))
        if ep is None or not hasattr(self.streamer, "prefetch"):  # only through the gateway
            return None
        return direct_url(self.ctx.settings, ep, expires)

    async def start_retrieval(self, episode: StoredEpisode) -> Retrieval:
        """Ask the gateway to start reading the episode while the sponsor screen is shown."""
        ep = self._episodes.get(episode.external_id)
        streamer = self.streamer
        if ep is not None and hasattr(streamer, "prefetch"):
            await streamer.prefetch(ep)  # quick and best effort: never delays or fails playback
        return READY

    async def media_info(self, episode: StoredEpisode) -> MediaInfo:
        ep = self._episode(episode)
        if not self.streamer.configured:
            raise VodProviderError("Telegram login is not configured")
        return MediaInfo(size=ep.size, mime_type=ep.mime_type or "video/mp4")

    async def open_range(self, episode: StoredEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        ep = self._episode(episode)
        try:
            body = await self.streamer.open_range(ep, start, end)
        except EpisodeUnavailable as exc:
            raise MediaUnavailable(str(exc)) from None
        except ProviderError as exc:
            raise VodProviderError(str(exc)) from None
        async for chunk in body:
            yield chunk
