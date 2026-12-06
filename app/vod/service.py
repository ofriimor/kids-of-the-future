"""VodService: the catalog, playback, access steps and admin actions.

Glue between the store, the providers, the sync pipeline and the HTTP API.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable

from app.config import Settings
from app.vod.config import VodConfig, VodConfigError, load_vod_config
from app.vod.models import (
    CatalogResponse,
    EpisodeView,
    PlayResponse,
    SeasonView,
    ShowCard,
    ShowDetail,
    StoredEpisode,
    StoredShow,
)
from app.vod.providers import build_vod_provider
from app.vod.providers.base import MediaInfo, ProviderContext, VodProvider
from app.vod.store import VodStore
from app.vod.sync import SyncService
from app.vod.tokens import TokenSigner

log = logging.getLogger("rktv.vod")

NEW_WINDOW = 7 * 86400


class VodNotFound(Exception):
    pass


class AccessPending(Exception):
    def __init__(self, remaining: float) -> None:
        super().__init__(f"access step not completed ({remaining:.0f}s left)")
        self.remaining = remaining


class VodService:
    def __init__(self, settings: Settings, config: VodConfig, store: VodStore,
                 providers: dict[str, VodProvider], clock: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.config = config
        self.store = store
        self.providers = providers
        self.clock = clock
        self.sync = SyncService(store, providers, clock)
        secret = settings.vod_secret.get_secret_value().encode()
        if not secret:  # generated once and kept in the database, so links survive restarts
            stored = store.get_setting("token_secret")
            if stored is None:
                stored = secrets.token_urlsafe(32)
                store.set_setting("token_secret", stored)
            secret = stored.encode()
        self.signer = TokenSigner(secret)
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ construction
    @classmethod
    def build(cls, settings: Settings, clock: Callable[[], float] = time.time) -> "VodService | None":
        if not settings.vod_enabled:
            return None
        try:
            config = load_vod_config(settings.vod_config)
        except VodConfigError as exc:
            log.error("%s: VOD disabled", exc)
            return None
        if config is None:
            log.info("No %s: VOD disabled", settings.vod_config.name)
            return None
        providers: dict[str, VodProvider] = {}
        for pc in config.providers:
            if not pc.enabled:
                continue
            ctx = ProviderContext(settings=settings, cache_dir=settings.workspace_dir / "vod-cache" / pc.id)
            try:
                providers[pc.id] = build_vod_provider(pc, ctx)
            except Exception as exc:  # one bad entry mustn't take VOD down
                log.error("VOD provider %s not started: %s", pc.id, exc)
        return cls(settings, config, VodStore(settings.vod_db), providers, clock)

    async def start(self, run_sync: bool = True) -> None:
        if run_sync:
            self._task = asyncio.create_task(self.sync.run_forever(self.config.sync_interval_minutes * 60))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        for prov in self.providers.values():
            with contextlib.suppress(Exception):
                await prov.aclose()
        self.store.close()

    # ------------------------------------------------------------ state
    @property
    def enabled(self) -> bool:
        return self.config.enabled and self.store.get_setting("kill_switch", "off") != "on"

    @property
    def epoch(self) -> int:
        return int(self.store.get_setting("token_epoch", "0") or 0)

    def _visible_show(self, show: StoredShow | None) -> bool:
        return show is not None and show.provider_id in self.providers and show.status == "active" and show.available

    def _playable(self, show: StoredShow) -> list[StoredEpisode]:
        now = self.clock()
        return [e for e in self.store.episodes(show.id) if e.playable(now)]

    @staticmethod
    def _episode_view(e: StoredEpisode) -> EpisodeView:
        return EpisodeView(id=e.id, season=e.season, number=e.number, title=e.title, description=e.description,
                           duration_seconds=e.duration_seconds, interactive=e.interactive, expires_at=e.expires_at)

    def _card(self, show: StoredShow, eps: list[StoredEpisode]) -> ShowCard:
        now = self.clock()
        return ShowCard(
            id=show.id, title=show.title, description=show.description, color=show.color,
            poster_url=f"/api/vod/posters/{show.id}" if show.has_poster else None,
            season_count=len({e.season for e in eps}), episode_count=len(eps),
            new_episodes=sum(1 for e in eps if now - e.first_seen < NEW_WINDOW),
        )

    # ------------------------------------------------------------ catalog
    def catalog(self) -> CatalogResponse:
        cards = []
        for show in self.store.shows(set(self.providers)):
            if not self._visible_show(show):
                continue
            eps = self._playable(show)
            if eps:
                cards.append(self._card(show, eps))
        return CatalogResponse(shows=cards, updated_at=self.store.last_change())

    def show_detail(self, show_id: str) -> ShowDetail:
        show = self.store.show(show_id)
        if not self._visible_show(show):
            raise VodNotFound(show_id)
        eps = self._playable(show)
        if not eps:
            raise VodNotFound(show_id)
        seasons: dict[int, list[EpisodeView]] = {}
        for e in eps:
            seasons.setdefault(e.season, []).append(self._episode_view(e))
        return ShowDetail(**self._card(show, eps).model_dump(),
                          seasons=[SeasonView(number=n, episodes=v) for n, v in sorted(seasons.items())])

    def _resolve(self, episode_id: str) -> tuple[StoredEpisode, StoredShow, VodProvider]:
        ep = self.store.episode(episode_id)
        show = self.store.show(ep.show_id) if ep else None
        if ep is None or not self._visible_show(show) or not ep.playable(self.clock()):
            raise VodNotFound(episode_id)
        return ep, show, self.providers[ep.provider_id]

    def _next_episode(self, ep: StoredEpisode, show: StoredShow) -> str | None:
        eps = self._playable(show)
        ids = [e.id for e in eps]
        i = ids.index(ep.id) if ep.id in ids else -1
        return ids[i + 1] if 0 <= i < len(ids) - 1 else None

    # ------------------------------------------------------------ playback
    def _granted(self, ep: StoredEpisode, show: StoredShow) -> PlayResponse:
        expires = self.clock() + self.settings.vod_link_ttl_minutes * 60
        if ep.expires_at:
            expires = min(expires, ep.expires_at)
        token = self.signer.sign(ep.id, expires, self.epoch)
        return PlayResponse(status="ok", url=f"/api/vod/media/{token}", expires_at=expires,
                            episode=self._episode_view(ep), show_id=show.id, show_title=show.title,
                            next_episode_id=self._next_episode(ep, show))

    async def play(self, episode_id: str) -> PlayResponse:
        ep, show, prov = self._resolve(episode_id)
        if ep.interactive:
            cid = self.store.create_challenge(ep.id, self.clock())
            step = await prov.access_step(ep, cid)
            if step is not None:
                return PlayResponse(status="access_required", episode=self._episode_view(ep), show_id=show.id,
                                    show_title=show.title, next_episode_id=self._next_episode(ep, show),
                                    challenge_id=cid, access=step)
        return self._granted(ep, show)

    async def challenge_opened(self, challenge_id: str) -> dict:
        """The viewer opened the sponsor page (served by this app, for providers that use it)."""
        ch = self.store.challenge(challenge_id)
        if ch is None or ch["verified_at"]:
            raise VodNotFound(challenge_id)
        ep, show, prov = self._resolve(ch["episode_id"])
        step = await prov.access_step(ep, challenge_id)
        self.store.mark_challenge(challenge_id, "opened_at", self.clock())
        opened = self.store.challenge(challenge_id)["opened_at"]
        wait = step.min_wait_seconds if step else 0
        return {"wait_seconds": wait, "remaining_seconds": max(0.0, opened + wait - self.clock()),
                "show_title": show.title, "episode": ep.number, "season": ep.season}

    async def confirm(self, challenge_id: str) -> PlayResponse:
        ch = self.store.challenge(challenge_id)
        if ch is None or ch["verified_at"] or self.clock() - ch["created_at"] > 3600:
            raise VodNotFound(challenge_id)
        ep, show, prov = self._resolve(ch["episode_id"])
        if not await prov.verify_access(ep, ch):
            step = await prov.access_step(ep, challenge_id)
            waited = self.clock() - ch["opened_at"] if ch["opened_at"] else 0
            raise AccessPending(max(0.0, (step.min_wait_seconds if step else 0) - waited))
        self.store.mark_challenge(challenge_id, "verified_at", self.clock())
        return self._granted(ep, show)

    def episode_for_token(self, token: str) -> tuple[StoredEpisode, VodProvider]:
        episode_id = self.signer.verify(token, self.clock(), self.epoch)
        if episode_id is None:
            raise VodNotFound("token")
        ep, _, prov = self._resolve(episode_id)
        return ep, prov

    async def media_info(self, ep: StoredEpisode, prov: VodProvider) -> MediaInfo:
        info = await prov.media_info(ep)
        if info.size != ep.size:
            self.store.update_episode_size(ep.id, info.size)
        return info

    def open_range(self, ep: StoredEpisode, prov: VodProvider, start: int, end: int) -> AsyncIterator[bytes]:
        return prov.open_range(ep, start, end)

    async def poster(self, show_id: str) -> tuple[bytes, str]:
        show = self.store.show(show_id)
        if not self._visible_show(show) or not show.has_poster:
            raise VodNotFound(show_id)
        result = await self.providers[show.provider_id].poster(show)
        if result is None:
            raise VodNotFound(show_id)
        return result

    # ------------------------------------------------------------ admin
    def overview(self) -> dict:
        now = self.clock()
        providers = []
        for pc in self.config.providers:
            providers.append({
                "id": pc.id, "type": pc.type, "title": pc.title or pc.id, "license": pc.license,
                "enabled": pc.enabled, "running": pc.id in self.providers,
                "allow": pc.allow, "deny": pc.deny, "status": self.store.provider_status(pc.id),
            })
        eps_by_show: dict[str, list[StoredEpisode]] = {}
        for e in self.store.episodes():
            eps_by_show.setdefault(e.show_id, []).append(e)
        shows = []
        for s in self.store.shows():
            eps = eps_by_show.get(s.id, [])
            shows.append({
                "id": s.id, "provider_id": s.provider_id, "title": s.title, "status": s.status,
                "available": s.available, "first_seen": s.first_seen, "last_seen": s.last_seen,
                "episodes": [{"id": e.id, "season": e.season, "number": e.number, "title": e.title,
                              "status": e.status, "available": e.available, "interactive": e.interactive,
                              "expires_at": e.expires_at, "playable": e.playable(now)} for e in eps],
            })
        return {"enabled": self.enabled, "config_enabled": self.config.enabled,
                "kill_switch": self.store.get_setting("kill_switch", "off") == "on", "token_epoch": self.epoch,
                "providers": providers, "shows": shows, "audit": self.store.audit_log(50)}

    def set_status(self, kind: str, item_id: str, status: str, actor: str) -> None:
        table = {"show": "shows", "episode": "episodes"}.get(kind)
        if table is None or not self.store.set_status(table, item_id, status):
            raise VodNotFound(item_id)
        self.store.audit(actor, f"{kind}.{status}", item_id)

    def set_kill_switch(self, on: bool, actor: str) -> None:
        self.store.set_setting("kill_switch", "on" if on else "off")
        self.store.audit(actor, "kill_switch.on" if on else "kill_switch.off")

    def revoke_links(self, actor: str) -> int:
        epoch = self.epoch + 1
        self.store.set_setting("token_epoch", str(epoch))
        self.store.audit(actor, "links.revoke_all", detail=f"epoch={epoch}")
        return epoch

    async def sync_now(self, provider_id: str | None, actor: str) -> list[dict]:
        results = await self.sync.sync(provider_id, force=True)
        self.store.audit(actor, "sync.manual", provider_id or "*",
                         "; ".join(f"{r.provider_id}={r.status}" for r in results))
        return [r.__dict__ for r in results]
