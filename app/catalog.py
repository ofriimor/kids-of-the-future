"""The broadcast catalog used by the serverless (Vercel) mode.

Built once on your own computer by ``python -m scripts.build_catalog`` (it talks
to the Telegram bot, which is far too slow to do on every serverless request)
and committed as ``config/catalog.json``. It holds no secrets: show names,
episode numbers, durations and the ids of the bot's messages in *your* chat,
which are useless without your Telegram login.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, Field

from app.models import ID_PATTERN, Episode, Show

CATALOG_VERSION = 1
# Browsers play MP4 (H.264/AAC) natively; anything else can't be converted on Vercel.
PLAYABLE_MIME_TYPES = {"video/mp4", "video/quicktime", "video/x-m4v"}


class CatalogEpisode(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    show_id: str = Field(pattern=ID_PATTERN)
    season: int = Field(ge=1, le=999)
    episode: int = Field(ge=1, le=9999)
    title: str = ""
    duration_seconds: float = Field(gt=0, le=6 * 3600)
    duration_estimated: bool = False
    message_id: int = Field(gt=0)
    doc_id: int
    size: int = Field(ge=0)
    mime_type: str = ""

    @property
    def playable(self) -> bool:
        return self.size > 0 and self.mime_type.lower() in PLAYABLE_MIME_TYPES

    @property
    def media_id(self) -> str:
        """URL-safe id: "s33:d123" -> "s33-d123"."""
        return self.id.replace(":", "-")


class Catalog(BaseModel):
    version: int = CATALOG_VERSION
    # Unix time the timetable is anchored to. Changing it reshuffles the schedule.
    epoch: float
    generated_at: float
    shows: list[Show]
    episodes: list[CatalogEpisode]

    def to_episode(self, ep: CatalogEpisode) -> Episode:
        show = self.show(ep.show_id)
        return Episode(
            id=ep.id,
            show_id=ep.show_id,
            show_title=show.title if show else ep.show_id,
            season=ep.season,
            episode=ep.episode,
            title=ep.title,
            duration_seconds=ep.duration_seconds,
            duration_estimated=ep.duration_estimated,
        )

    def show(self, show_id: str) -> Show | None:
        return next((s for s in self.shows if s.id == show_id), None)


def load_catalog_file(path: Path) -> Catalog | None:
    """The catalog, or None if the file doesn't exist yet."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return Catalog.model_validate(json.loads(raw))


def save_catalog_file(catalog: Catalog, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(catalog.model_dump(mode="json"), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)
