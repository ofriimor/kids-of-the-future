"""Mock provider: original sample series, rendered locally by FFmpeg.

For development, tests and demos. No third-party content: every episode is
generated from FFmpeg's built-in test patterns and a procedural chime (the same
renderer as the live channel's demo mode), on first play, into a cache folder.

It also exercises the platform's harder paths:
* ``interactive_every``: every Nth episode requires a sponsor step. The
  sponsor page is part of this app (``/vod/sponsor/<challenge>``); the viewer
  opens it themselves and must stay ``sponsor_seconds`` before the server
  accepts the step as done.
* ``expiring_hours``: the last episode of each series expires after this long
  (relative to the server start), to show expiry handling.
* ``retrieval_seconds``: episodes are prepared asynchronously, like a source
  with a server-side job: rendering starts in the background on the first
  play and the episode is "ready" once the render is done *and* this much time
  has passed. ``retrieval_fail_every``: every Nth episode's job fails, to
  exercise the error path.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import zlib
from collections.abc import AsyncIterator
from html import escape

from pydantic import BaseModel, Field

from app.models import Episode
from app.providers.demo_provider import PATTERNS, DemoProvider, DemoShowConfig
from app.vod.models import AccessStep, DiscoveredEpisode, DiscoveredShow, StoredEpisode, StoredShow
from app.vod.providers.base import (
    MediaInfo,
    MediaUnavailable,
    ProviderCapabilities,
    Retrieval,
    VodProvider,
    VodProviderError,
)
from app.vod.providers.files import iter_file_range


class MockShow(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    title: str
    description: str = ""
    color: str = Field("#6a2bc4", pattern=r"^#[0-9a-fA-F]{6}$")
    pattern: str = "testsrc2"
    tone_hz: int = Field(440, ge=110, le=1760)
    seasons: int = Field(1, ge=1, le=10)
    episodes_per_season: int = Field(3, ge=1, le=30)


DEFAULT_SHOWS = [
    MockShow(id="pixel-adventures", title="הרפתקאות הפיקסלים", color="#6a2bc4", pattern="testsrc2", tone_hz=523,
             seasons=2, episodes_per_season=4,
             description="פיקסלים קטנים יוצאים למסע בין צבעים, מספרים ושעונים מתקתקים."),
    MockShow(id="color-lab", title="מעבדת הצבעים", color="#ff7a1a", pattern="bars", tone_hz=440,
             seasons=1, episodes_per_season=5,
             description="פסי צבע של פעם מנגנים מנגינה של קופסת נגינה."),
    MockShow(id="garden-of-life", title="גן החיים", color="#4f9e00", pattern="life", tone_hz=587,
             seasons=2, episodes_per_season=3,
             description="תאים קטנים נולדים, גדלים ומשנים צורה, פרק אחרי פרק."),
    MockShow(id="robot-stairs", title="מדרגות הרובוט", color="#27b7d3", pattern="cells", tone_hz=392,
             seasons=1, episodes_per_season=4,
             description="רובוט מצייר מדרגות ומשולשים ולא עוצר לרגע."),
]


class MockOptions(BaseModel):
    shows: list[MockShow] = Field(default_factory=lambda: list(DEFAULT_SHOWS))
    min_seconds: int = Field(40, ge=5, le=600)
    max_seconds: int = Field(75, ge=5, le=600)
    interactive_every: int = Field(3, ge=0, le=100)  # 0 = never
    sponsor_seconds: float = Field(10, ge=0, le=120)
    expiring_hours: float = Field(0, ge=0)  # 0 = nothing expires
    retrieval_seconds: float = Field(0, ge=0, le=300)  # 0 = episodes are ready right away
    retrieval_fail_every: int = Field(0, ge=0, le=100)  # 0 = jobs never fail


class MockProvider(VodProvider):
    type = "mock"
    capabilities = ProviderCapabilities(official_api=True, server_retrieval=True, async_retrieval=True,
                                        viewer_step=True, partner_ads=True)

    def __init__(self, config, ctx) -> None:
        super().__init__(config, ctx)
        self.opts = MockOptions.model_validate(config.options)
        for show in self.opts.shows:
            if show.pattern not in PATTERNS:
                raise ValueError(f"Unknown mock pattern {show.pattern!r}")
        self._started = time.time()
        self._render_locks: dict[str, asyncio.Lock] = {}
        self._jobs: dict[str, asyncio.Task] = {}
        self.ctx.cache_dir.mkdir(parents=True, exist_ok=True)

    def _duration(self, key: str) -> int:
        lo, hi = sorted((self.opts.min_seconds, self.opts.max_seconds))
        return lo + zlib.crc32(key.encode()) % (hi - lo + 1)

    async def discover(self) -> list[DiscoveredShow]:
        out = []
        n = 0
        for show in self.opts.shows:
            eps = []
            for season in range(1, show.seasons + 1):
                for number in range(1, show.episodes_per_season + 1):
                    n += 1
                    key = f"{show.id}:s{season:02d}e{number:02d}"
                    last = season == show.seasons and number == show.episodes_per_season
                    eps.append(DiscoveredEpisode(
                        external_id=key, season=season, number=number,
                        title=f"פרק {number}",
                        description=f"{show.title}: עונה {season}, פרק {number}. פרק הדגמה מקורי.",
                        duration_seconds=float(self._duration(key)),
                        interactive=bool(self.opts.interactive_every) and n % self.opts.interactive_every == 0,
                        expires_at=(self._started + self.opts.expiring_hours * 3600)
                        if last and self.opts.expiring_hours else None,
                        ref={"show": show.id},
                    ))
            out.append(DiscoveredShow(external_id=show.id, title=show.title, description=show.description,
                                      color=show.color, has_poster=True, episodes=eps))
        return out

    # ------------------------------------------------------------ media
    def _path(self, episode: StoredEpisode):
        safe = episode.external_id.replace(":", "_")
        return self.ctx.cache_dir / f"{safe}.mp4"

    async def _render(self, episode: StoredEpisode):
        path = self._path(episode)
        lock = self._render_locks.setdefault(episode.external_id, asyncio.Lock())
        async with lock:
            if path.exists() and path.stat().st_size > 0:
                return path
            show = next((s for s in self.opts.shows if s.id == episode.ref.get("show")), None)
            if show is None:
                raise MediaUnavailable("Unknown mock show")
            demo_show = DemoShowConfig(id=show.id, title=show.title, pattern=show.pattern, tone_hz=show.tone_hz)
            demo_ep = Episode(id=episode.external_id, show_id=show.id, show_title=show.title,
                              season=max(1, episode.season), episode=max(1, episode.number),
                              duration_seconds=episode.duration_seconds or 60)
            renderer = DemoProvider.from_shows([demo_show], [demo_ep], self.ctx.settings.ffmpeg_path)
            part = path.with_suffix(".part")
            try:
                await renderer.fetch_episode(demo_ep.id, part, max_bytes=self.ctx.settings.max_file_bytes)
                part.replace(path)
                self._trim_cache(keep=path)
            except Exception as exc:
                part.unlink(missing_ok=True)
                raise VodProviderError(f"Could not render mock episode: {exc}") from exc
            return path

    def _trim_cache(self, keep, limit: int = 6) -> None:
        """Keep only the most recent renders (serverless temp folders are small)."""
        files = sorted(self.ctx.cache_dir.glob("*.mp4"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old in files[limit:]:
            if old != keep:
                with contextlib.suppress(OSError):  # still open on Windows: try again next time
                    old.unlink()

    async def media_info(self, episode: StoredEpisode) -> MediaInfo:
        path = await self._render(episode)
        return MediaInfo(size=path.stat().st_size)

    async def open_range(self, episode: StoredEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        path = await self._render(episode)
        async for chunk in iter_file_range(path, start, end):
            yield chunk

    async def poster(self, show: StoredShow) -> tuple[bytes, str] | None:
        title = escape(show.title)
        c = show.color
        svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 420">
<defs><pattern id="d" width="18" height="18" patternUnits="userSpaceOnUse">
<circle cx="3" cy="3" r="2.2" fill="#ffffff" opacity=".22"/></pattern></defs>
<rect width="300" height="420" fill="{c}"/><rect width="300" height="420" fill="url(#d)"/>
<circle cx="150" cy="170" r="92" fill="#ffffff" opacity=".18"/>
<rect x="88" y="120" width="124" height="96" rx="18" fill="#1c0f33"/>
<rect x="100" y="132" width="100" height="72" rx="10" fill="{c}" opacity=".85"/>
<path d="M136 154 l28 14 l-28 14z" fill="#fff"/>
<rect x="0" y="300" width="300" height="120" fill="#1c0f33" opacity=".88"/>
<text x="150" y="368" text-anchor="middle" font-family="Secular One, Rubik, Arial" font-size="34"
 fill="#ffffff" direction="rtl">{title}</text></svg>"""
        return svg.encode("utf-8"), "image/svg+xml"

    # ------------------------------------------------------------ asynchronous retrieval
    def _rendered(self, episode: StoredEpisode) -> bool:
        path = self._path(episode)
        return path.exists() and path.stat().st_size > 0

    def _kick(self, episode: StoredEpisode) -> asyncio.Task:
        """Start rendering in the background (once per process; any instance can pick it up)."""
        task = self._jobs.get(episode.external_id)
        if task is None or (task.done() and not self._rendered(episode)):
            task = asyncio.create_task(self._render(episode))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # no "never retrieved" warning
            self._jobs[episode.external_id] = task
        return task

    def _fails(self, episode: StoredEpisode) -> bool:
        every = self.opts.retrieval_fail_every
        return bool(every) and (episode.season * 100 + episode.number) % every == 0

    async def start_retrieval(self, episode: StoredEpisode) -> Retrieval:
        if not self.opts.retrieval_seconds:
            return Retrieval("ready")
        if self._fails(episode):
            return Retrieval("pending", ticket="fail", retry_after=2, message="מכינים את הפרק")
        self._kick(episode)
        return Retrieval("pending", ticket="r1", retry_after=2, progress=0.0, message="מכינים את הפרק")

    async def check_retrieval(self, episode: StoredEpisode, ticket: str, started_at: float) -> Retrieval:
        wait = self.opts.retrieval_seconds
        elapsed = time.time() - started_at
        if ticket == "fail" and elapsed >= min(wait, 3):
            return Retrieval("failed", message="המקור לא הצליח להכין את הפרק", retryable=True)
        task = self._kick(episode)
        if task.done() and not self._rendered(episode):
            return Retrieval("failed", message="המקור לא הצליח להכין את הפרק", retryable=True)
        if elapsed >= wait and self._rendered(episode):
            return Retrieval("ready", progress=1.0)
        return Retrieval("pending", ticket=ticket, retry_after=min(2.0, max(0.5, wait - elapsed)),
                         progress=round(min(0.95, elapsed / wait), 2), message="מכינים את הפרק")

    # ------------------------------------------------------------ sponsor step
    async def access_step(self, episode: StoredEpisode, challenge_id: str) -> AccessStep | None:
        if not episode.interactive:
            return None
        seconds = self.opts.sponsor_seconds
        return AccessStep(
            url=f"/vod/sponsor/{challenge_id}",
            title="הודעת חסות",
            message=f"על מנת לצפות בפרק יש לצפות בהודעת החסות במשך {seconds:.0f} שניות. "
                    "ההודעה נפתחת בלשונית חדשה, ואחרי שתסיימו חזרו לכאן ולחצו על \"לצפייה בפרק\".",
            button_label="לצפייה בהודעת החסות",
            min_wait_seconds=seconds,
        )

    async def verify_access(self, episode: StoredEpisode, challenge: dict) -> bool:
        opened = challenge.get("opened_at")
        return opened is not None and time.time() - opened >= self.opts.sponsor_seconds
