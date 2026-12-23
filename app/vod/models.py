"""VOD data models: what providers report, what is stored, what clients see."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# ------------------------------------------------------------------ providers -> sync


class AccessStep(BaseModel):
    """An interactive step the *viewer* must complete before playback.

    Used when a provider requires it (for example a sponsor message). The app
    never completes it on the viewer's behalf: it shows the message, opens the
    provider's URL in a new tab only when the viewer clicks, and asks the
    provider to verify before handing out a playback link.
    """

    kind: Literal["external_link"] = "external_link"
    url: str
    title: str = Field(max_length=200)
    message: str = Field(max_length=1000)
    button_label: str = Field("המשך", max_length=60)
    min_wait_seconds: float = Field(0, ge=0, le=600)


class DiscoveredEpisode(BaseModel):
    external_id: str = Field(min_length=1, max_length=512)
    season: int = Field(1, ge=0, le=999)
    number: int = Field(ge=0, le=99_999)
    title: str = Field("", max_length=200)
    description: str = Field("", max_length=2000)
    duration_seconds: float | None = Field(None, gt=0, le=12 * 3600)
    size: int = Field(0, ge=0)  # 0 = unknown until the provider prepares the file
    mime_type: str = "video/mp4"
    interactive: bool = False  # an AccessStep is required before playback
    expires_at: float | None = None  # unix time the provider stops offering it
    ref: dict[str, Any] = Field(default_factory=dict)  # provider-private; never sent to clients


class DiscoveredShow(BaseModel):
    external_id: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field("", max_length=2000)
    color: str = Field("#6a2bc4", pattern=r"^#[0-9a-fA-F]{6}$")
    sort_key: str = ""
    has_poster: bool = False
    ref: dict[str, Any] = Field(default_factory=dict)
    episodes: list[DiscoveredEpisode]


# ------------------------------------------------------------------ stored rows

Status = Literal["active", "hidden", "removed"]


class StoredShow(BaseModel):
    id: str
    provider_id: str
    external_id: str
    title: str
    description: str
    color: str
    sort_key: str
    has_poster: bool
    ref: dict[str, Any]
    status: Status
    available: bool
    first_seen: float
    last_seen: float


class StoredEpisode(BaseModel):
    id: str
    show_id: str
    provider_id: str
    external_id: str
    season: int
    number: int
    title: str
    description: str
    duration_seconds: float | None
    size: int
    mime_type: str
    interactive: bool
    expires_at: float | None
    ref: dict[str, Any]
    status: Status
    available: bool
    first_seen: float
    last_seen: float

    def playable(self, now: float) -> bool:
        return self.status == "active" and self.available and (self.expires_at is None or self.expires_at > now)


# ------------------------------------------------------------------ public API views


class EpisodeView(BaseModel):
    id: str
    season: int
    number: int
    title: str
    description: str
    duration_seconds: float | None
    interactive: bool
    expires_at: float | None


class SeasonView(BaseModel):
    number: int
    episodes: list[EpisodeView]


class ShowCard(BaseModel):
    id: str
    title: str
    description: str
    color: str
    poster_url: str | None
    season_count: int
    episode_count: int
    new_episodes: int  # first seen in the last 7 days
    section: Literal["vod", "vod_young"] = "vod"  # which library shows it (app/vod/classification.py)


class ShowDetail(ShowCard):
    seasons: list[SeasonView]


class CatalogResponse(BaseModel):
    shows: list[ShowCard]
    updated_at: float


class VodStatus(BaseModel):
    enabled: bool
    reason: str | None = None


class SponsorView(BaseModel):
    title: str
    text: str
    image_url: str | None = None
    link_url: str | None = None
    link_label: str = ""


class PreparingView(BaseModel):
    job_id: str
    server_time: float  # for the countdown: the page's clock may differ
    poll_after_seconds: float
    started_at: float
    timeout_at: float
    ready: bool = False  # the episode is ready; only the sponsor's minimum time is left
    show_until: float | None = None  # when the sponsor's minimum time ends
    progress: float | None = None
    message: str = ""
    sponsor: SponsorView | None = None


class PlayResponse(BaseModel):
    status: Literal["ok", "access_required", "preparing"]
    url: str | None = None
    fallback_url: str | None = None  # the same video through the site
    expires_at: float | None = None
    episode: EpisodeView
    show_id: str
    show_title: str
    next_episode_id: str | None = None
    challenge_id: str | None = None
    access: AccessStep | None = None
    preparing: PreparingView | None = None
