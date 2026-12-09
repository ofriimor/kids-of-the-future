"""VodService: the catalog, playback, access steps and admin actions.

Glue between the store, the providers, the sync pipeline and the HTTP API.

Serverless mode (Vercel) is *stateless*: each instance keeps its own catalog
in a temp-folder database, refreshed on demand; access steps are signed values
instead of database rows; admin actions are read-only, because a change on
one instance would not reach the others.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable

from app.config import Settings
from app.vod.classification import Classifier, normalize_title
from app.vod.config import VodConfig, VodConfigError, load_vod_config
from app.vod.models import (
    CatalogResponse,
    EpisodeView,
    PlayResponse,
    PreparingView,
    SeasonView,
    ShowCard,
    ShowDetail,
    SponsorView,
    StoredEpisode,
    StoredShow,
)
from app.vod.providers import build_vod_provider
from app.vod.providers.base import MediaInfo, ProviderContext, Retrieval, VodProvider
from app.vod.store import VodStore
from app.vod.sync import SyncService
from app.vod.tokens import TokenSigner

log = logging.getLogger("rktv.vod")

NEW_WINDOW = 7 * 86400


class VodNotFound(Exception):
    pass


class ReadOnly(Exception):
    """Admin changes are not possible in serverless mode."""


CHALLENGE_TTL = 3600


class RetrievalFailed(Exception):
    """The episode could not be prepared (the source said so, or it took too long)."""

    def __init__(self, message: str, *, retryable: bool = True, timeout: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.timeout = timeout


MIN_POLL, MAX_POLL = 1.0, 10.0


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
        self.classifier = Classifier.load(settings.vod_classification)
        self.stateless = settings.serverless
        self._refresh_lock = asyncio.Lock()
        self._last_refresh: float | None = None
        secret = settings.vod_secret.get_secret_value().encode()
        if not secret and self.stateless:
            # Every instance must sign the same way: derive the key from a secret Vercel already has.
            base = (settings.telegram_session_string.get_secret_value()
                    or settings.telegram_gateway_token.get_secret_value()
                    or settings.admin_token.get_secret_value()).encode()
            if base:
                secret = hmac.new(base, b"rktv-vod-link-signing", hashlib.sha256).hexdigest().encode()
            else:
                log.warning("No RKTV_VOD_SECRET on a serverless host: links only work on the instance that made them")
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

    async def ensure_fresh(self) -> None:
        """Serverless: sync on the first request of an instance, then every sync interval."""
        if not self.stateless:
            return
        interval = self.config.sync_interval_minutes * 60
        if self._last_refresh is not None and self.clock() - self._last_refresh < interval:
            return
        async with self._refresh_lock:
            if self._last_refresh is not None and self.clock() - self._last_refresh < interval:
                return
            await self.sync.sync()
            self._last_refresh = self.clock()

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
            section=self.classifier.lookup(show.provider_id, show.external_id, show.title).effective_section,
        )

    # ------------------------------------------------------------ catalog
    def catalog(self, section: str | None = None) -> CatalogResponse:
        by_title: dict[str, ShowCard] = {}
        for show in self.store.shows(set(self.providers)):
            if not self._visible_show(show):
                continue
            eps = self._playable(show)
            if not eps:
                continue
            card = self._card(show, eps)
            # The same series from two sources: list it once, the copy with more playable episodes.
            key = normalize_title(card.title)
            if key not in by_title or card.episode_count > by_title[key].episode_count:
                by_title[key] = card
        cards = [c for c in by_title.values() if section is None or c.section == section]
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
        local = f"/api/vod/media/{self.signer.sign(ep.id, expires, self.epoch)}"
        direct = self.providers[ep.provider_id].direct_url(ep, expires)
        return PlayResponse(status="ok", url=direct or local, fallback_url=local if direct else None, expires_at=expires,
                            episode=self._episode_view(ep), show_id=show.id, show_title=show.title,
                            next_episode_id=self._next_episode(ep, show))

    async def play(self, episode_id: str) -> PlayResponse:
        ep, show, prov = self._resolve(episode_id)
        if ep.interactive:
            cid = (self.signer.seal("c", ep.id, self.clock()) if self.stateless
                   else self.store.create_challenge(ep.id, self.clock()))
            step = await prov.access_step(ep, cid)
            if step is not None:
                return PlayResponse(status="access_required", episode=self._episode_view(ep), show_id=show.id,
                                    show_title=show.title, next_episode_id=self._next_episode(ep, show),
                                    challenge_id=cid, access=step)
        return await self._retrieve(ep, show, prov)

    def _challenge(self, challenge_id: str, proof: str | None) -> dict | None:
        """The challenge record: a database row, or (serverless) rebuilt from signed values."""
        if not self.stateless:
            return self.store.challenge(challenge_id)
        fields = self.signer.unseal(challenge_id, "c", 2)
        if fields is None:
            return None
        opened = None
        if proof:
            pf = self.signer.unseal(proof, "o", 2)
            if pf is not None and pf[0] == challenge_id:
                opened = float(pf[1])
        return {"id": challenge_id, "episode_id": fields[0], "created_at": float(fields[1]),
                "opened_at": opened, "verified_at": None}

    async def challenge_opened(self, challenge_id: str, proof: str | None = None) -> dict:
        """The viewer opened the sponsor page (served by this app, for providers that use it)."""
        ch = self._challenge(challenge_id, proof)
        if ch is None or ch["verified_at"] or self.clock() - ch["created_at"] > CHALLENGE_TTL:
            raise VodNotFound(challenge_id)
        ep, show, prov = self._resolve(ch["episode_id"])
        step = await prov.access_step(ep, challenge_id)
        if self.stateless:  # the first opening counts, like COALESCE in the database
            opened = ch["opened_at"] if ch["opened_at"] is not None else float(int(self.clock()))
        else:
            self.store.mark_challenge(challenge_id, "opened_at", self.clock())
            opened = self.store.challenge(challenge_id)["opened_at"]
        wait = step.min_wait_seconds if step else 0
        return {"wait_seconds": wait, "remaining_seconds": max(0.0, opened + wait - self.clock()),
                "show_title": show.title, "episode": ep.number, "season": ep.season,
                "proof": self.signer.seal("o", challenge_id, opened)}

    async def confirm(self, challenge_id: str, proof: str | None = None) -> PlayResponse:
        ch = self._challenge(challenge_id, proof)
        if ch is None or ch["verified_at"] or self.clock() - ch["created_at"] > CHALLENGE_TTL:
            raise VodNotFound(challenge_id)
        ep, show, prov = self._resolve(ch["episode_id"])
        if not await prov.verify_access(ep, ch):
            step = await prov.access_step(ep, challenge_id)
            waited = self.clock() - ch["opened_at"] if ch["opened_at"] else 0
            raise AccessPending(max(0.0, (step.min_wait_seconds if step else 0) - waited))
        if not self.stateless:  # single use (serverless: the step simply expires after an hour)
            self.store.mark_challenge(challenge_id, "verified_at", self.clock())
        return await self._retrieve(ep, show, prov)

    # ------------------------------------------------------------ asynchronous retrieval
    # Sources that need time to prepare an episode: the viewer gets a job id
    # (a signed value, so it works on any serverless instance) and polls it,
    # while the page shows the site's own sponsor screen. Once the provider
    # says "ready" (and the sponsor's minimum time is over) the poll returns
    # a playback link like ``play`` does.
    def _sponsor(self) -> SponsorView | None:
        sp = self.config.sponsor
        if not sp.enabled:
            return None

        def safe(url: str, *, same_site: bool) -> str | None:
            if url.startswith("https://") or (same_site and url.startswith("/") and not url.startswith("//")):
                return url
            return None

        return SponsorView(title=sp.title, text=sp.text, image_url=safe(sp.image_url, same_site=True),
                           link_url=safe(sp.link_url, same_site=False), link_label=sp.link_label)

    def _preparing(self, ep: StoredEpisode, show: StoredShow, job_id: str, started: float,
                   r: Retrieval, *, ready: bool = False) -> PlayResponse:
        sp = self.config.sponsor
        show_until = started + sp.min_seconds if sp.enabled and sp.min_seconds else None
        poll = min(MAX_POLL, max(MIN_POLL, r.retry_after))
        if ready and show_until:
            poll = max(0.2, min(poll, show_until - self.clock()))
        return PlayResponse(
            status="preparing", episode=self._episode_view(ep), show_id=show.id, show_title=show.title,
            next_episode_id=self._next_episode(ep, show),
            preparing=PreparingView(job_id=job_id, server_time=self.clock(), poll_after_seconds=round(poll, 2), started_at=started,
                                    timeout_at=started + self.config.retrieval_timeout_seconds, ready=ready,
                                    show_until=show_until, progress=r.progress, message=r.message,
                                    sponsor=self._sponsor()))

    def _settle(self, ep, show, job_id: str, started: float, r: Retrieval) -> PlayResponse:
        if r.state == "failed":
            raise RetrievalFailed(r.message or "The source could not prepare this episode", retryable=r.retryable)
        if r.state == "ready":
            sp = self.config.sponsor
            if sp.enabled and self.clock() < started + sp.min_seconds:
                return self._preparing(ep, show, job_id, started, r, ready=True)
            return self._granted(ep, show)
        if r.state != "pending":
            raise RetrievalFailed(f"Unknown retrieval state {r.state!r}")
        return self._preparing(ep, show, job_id, started, r)

    async def _retrieve(self, ep: StoredEpisode, show: StoredShow, prov: VodProvider) -> PlayResponse:
        r = await prov.start_retrieval(ep)
        if r.state == "ready" and not self.config.sponsor.enabled:
            return self._granted(ep, show)  # nothing to wait for: play right away
        if "|" in r.ticket:
            raise RetrievalFailed("Invalid retrieval ticket from the provider", retryable=False)
        started = float(int(self.clock()))
        job_id = self.signer.seal("j", ep.id, r.ticket, started)
        return self._settle(ep, show, job_id, started, r)

    async def job(self, job_id: str) -> PlayResponse:
        fields = self.signer.unseal(job_id, "j", 3)
        if fields is None:
            raise VodNotFound("job")
        episode_id, ticket, started = fields[0], fields[1], float(fields[2])
        if self.clock() - started > CHALLENGE_TTL:
            raise VodNotFound("job")
        ep, show, prov = self._resolve(episode_id)
        if self.clock() > started + self.config.retrieval_timeout_seconds:
            raise RetrievalFailed("The episode took too long to prepare", timeout=True)
        r = await prov.check_retrieval(ep, ticket, started)
        return self._settle(ep, show, job_id, started, r)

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
    def _writable(self) -> None:
        if self.stateless:
            raise ReadOnly()

    def overview(self) -> dict:
        now = self.clock()
        providers = []
        for pc in self.config.providers:
            providers.append({
                "id": pc.id, "type": pc.type, "title": pc.title or pc.id, "license": pc.license,
                "enabled": pc.enabled, "running": pc.id in self.providers,
                "allow": pc.allow, "deny": pc.deny, "status": self.store.provider_status(pc.id),
                "capabilities": (dataclasses.asdict(self.providers[pc.id].capabilities)
                                 if pc.id in self.providers else None),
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
        return {"enabled": self.enabled, "config_enabled": self.config.enabled, "read_only": self.stateless,
                "kill_switch": self.store.get_setting("kill_switch", "off") == "on", "token_epoch": self.epoch,
                "providers": providers, "shows": shows, "audit": self.store.audit_log(50)}

    def set_status(self, kind: str, item_id: str, status: str, actor: str) -> None:
        self._writable()
        table = {"show": "shows", "episode": "episodes"}.get(kind)
        if table is None or not self.store.set_status(table, item_id, status):
            raise VodNotFound(item_id)
        self.store.audit(actor, f"{kind}.{status}", item_id)

    def set_kill_switch(self, on: bool, actor: str) -> None:
        self._writable()
        self.store.set_setting("kill_switch", "on" if on else "off")
        self.store.audit(actor, "kill_switch.on" if on else "kill_switch.off")

    def revoke_links(self, actor: str) -> int:
        self._writable()
        epoch = self.epoch + 1
        self.store.set_setting("token_epoch", str(epoch))
        self.store.audit(actor, "links.revoke_all", detail=f"epoch={epoch}")
        return epoch

    async def sync_now(self, provider_id: str | None, actor: str) -> list[dict]:
        self._writable()
        results = await self.sync.sync(provider_id, force=True)
        self.store.audit(actor, "sync.manual", provider_id or "*",
                         "; ".join(f"{r.provider_id}={r.status}" for r in results))
        return [r.__dict__ for r in results]
