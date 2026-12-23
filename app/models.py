"""Data models shared by the scheduler, the video manager and the API."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"


class MediaState(str, Enum):
    QUEUED = "QUEUED"
    DOWNLOADING = "DOWNLOADING"
    READY = "READY"
    PLAYING = "PLAYING"
    FINISHED = "FINISHED"
    DELETING = "DELETING"
    DELETED = "DELETED"
    FAILED = "FAILED"


SERVABLE_STATES = {MediaState.READY, MediaState.PLAYING}


class Show(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    title: str = Field(min_length=1, max_length=120)
    description: str = Field("", max_length=500)
    color: str = Field("#ffd23f", pattern=r"^#[0-9a-fA-F]{6}$")
    # Catalog number from the source (e.g. 17, 18, ... with gaps preserved).
    # Series air in ascending order of this number.
    number: int | None = Field(None, ge=0, le=1_000_000)


class Episode(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    show_id: str = Field(pattern=ID_PATTERN)
    show_title: str
    season: int = Field(ge=1, le=999)
    episode: int = Field(ge=0, le=9999)
    title: str = ""
    duration_seconds: float = Field(gt=0, le=6 * 3600)
    # True when the source gave no duration: the value is a planning estimate,
    # replaced by the real duration as soon as the file is downloaded.
    duration_estimated: bool = False


class Slot(BaseModel):
    """One entry in the broadcast timeline."""

    slot_id: str
    episode: Episode
    start: float  # unix epoch seconds (server clock)
    on_air: bool = False  # True once the media was ready and the clock started for real
    resumed: bool = False  # True if this slot started after a server restart/downtime

    @property
    def end(self) -> float:
        return self.start + self.episode.duration_seconds

    def offset(self, now: float) -> float:
        return min(max(0.0, now - self.start), self.episode.duration_seconds)


# --------------------------------------------------------------------------- API


ChannelStatus = Literal["on_air", "standby", "off_air"]


class MediaInfo(BaseModel):
    media_id: str
    url: str
    # Same video through the site, for browsers that refuse the gateway address
    # (e.g. a device on the gateway's own Tailscale network gets a private IP for it).
    fallback_url: str | None = None


class SlotView(BaseModel):
    slot_id: str
    show_id: str
    show_title: str
    title: str
    season: int
    episode: int
    duration_seconds: float
    duration_estimated: bool = False
    start_time: float
    end_time: float
    offset_seconds: float
    progress: float
    media_state: MediaState | None = None
    media: MediaInfo | None = None


class LiveResponse(BaseModel):
    status: ChannelStatus
    server_time: float
    now: SlotView | None
    next: SlotView | None
    message: str | None = None


class ScheduleResponse(BaseModel):
    status: ChannelStatus
    server_time: float
    slots: list[SlotView]


class NextResponse(BaseModel):
    server_time: float
    next: SlotView | None


class ShowView(Show):
    episode_count: int


class ShowsResponse(BaseModel):
    shows: list[ShowView]


class HealthResponse(BaseModel):
    status: Literal["ok"]
    provider: str
    channel_status: ChannelStatus
    catalog_episodes: int
    media: dict[str, int]
    workspace_bytes: int
    font_installed: bool = False
    telegram: str | None = None  # /health?telegram=1: "ok" or why the login fails
    session_fingerprint: str | None = None  # short hash of the login, to tell two logins apart


class ErrorResponse(BaseModel):
    error: str
    detail: str | None = None
