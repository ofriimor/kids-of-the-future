"""Local folder provider: video files you own, organized in folders.

Layout (any depth below a show folder works)::

    media-library/
      My Show/
        show.json            optional: {"title": "...", "description": "...", "color": "#ff7a1a"}
        poster.jpg           optional (.jpg, .jpeg, .png or .webp)
        Season 1/            or "עונה 1", "S01"; files can also sit directly in the show folder
          My Show S01E01.mp4 or "פרק 1.mp4", "Episode 1.mp4", "01 - Pilot.mp4"
        episodes.json        optional: {"S01E01.mp4": {"title": "...", "description": "..."}}

Only browser-playable files are listed (.mp4, .m4v). Durations are read from
the MP4 header. Files are served straight from disk, so it works offline.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import BaseModel

from app.config import PROJECT_ROOT
from app.mp4info import mp4_duration
from app.vod.models import DiscoveredEpisode, DiscoveredShow, StoredEpisode, StoredShow
from app.vod.providers.base import MediaInfo, MediaUnavailable, ProviderCapabilities, VodProvider, VodProviderError
from app.vod.providers.files import iter_file_range

log = logging.getLogger(__name__)

VIDEO_SUFFIXES = {".mp4", ".m4v"}
POSTER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
PALETTE = ["#6a2bc4", "#ff7a1a", "#4f9e00", "#27b7d3", "#ff4f9a", "#3b1478"]

SXXEYY = re.compile(r"\b[Ss](\d{1,3})\s*[Ee](\d{1,4})\b")
SEASON_DIR = re.compile(r"^(?:season|עונה|s)\s*[-_ ]?(\d{1,3})$", re.IGNORECASE)
EPISODE_WORD = re.compile(r"(?:episode|ep|פרק)\s*[-_ ]?(\d{1,4})", re.IGNORECASE)
LEADING_NUMBER = re.compile(r"^\s*(\d{1,4})(?!\d)")


class LocalFolderOptions(BaseModel):
    root: str = "media-library"


def parse_episode_name(rel: Path) -> tuple[int | None, int | None]:
    """(season, episode) from a path relative to the show folder."""
    season = episode = None
    if m := SXXEYY.search(rel.name):
        return int(m.group(1)), int(m.group(2))
    for part in rel.parts[:-1]:
        if m := SEASON_DIR.match(part.strip()):
            season = int(m.group(1))
    stem = rel.stem
    if m := EPISODE_WORD.search(stem):
        episode = int(m.group(1))
    elif m := LEADING_NUMBER.match(stem):
        episode = int(m.group(1))
    return season, episode


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring invalid %s: %s", path.name, exc)
        return {}


class LocalFolderProvider(VodProvider):
    type = "local_folder"
    capabilities = ProviderCapabilities(official_api=True, server_retrieval=True)

    def __init__(self, config, ctx) -> None:
        super().__init__(config, ctx)
        opts = LocalFolderOptions.model_validate(config.options)
        root = Path(opts.root)
        self.root = (root if root.is_absolute() else PROJECT_ROOT / root).resolve()

    def _inside(self, path: Path) -> Path:
        """Resolve a stored relative path, refusing anything outside the library."""
        full = (self.root / path).resolve()
        if full != self.root and self.root not in full.parents:
            raise MediaUnavailable("Path outside the media library")
        return full

    async def discover(self) -> list[DiscoveredShow]:
        if not self.root.is_dir():
            raise VodProviderError(f"Media folder not found: {self.root}")
        shows = []
        for i, show_dir in enumerate(sorted(p for p in self.root.iterdir() if p.is_dir() and not p.name.startswith("."))):
            meta = _read_json(show_dir / "show.json")
            ep_meta = _read_json(show_dir / "episodes.json")
            files = sorted(p for p in show_dir.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES)
            eps = []
            for j, f in enumerate(files, 1):
                rel = f.relative_to(show_dir)
                season, number = parse_episode_name(rel)
                extra = ep_meta.get(rel.as_posix()) or ep_meta.get(f.name) or {}
                eps.append(DiscoveredEpisode(
                    external_id=f.relative_to(self.root).as_posix(),
                    season=season or 1,
                    number=number or j,
                    title=str(extra.get("title") or (f"פרק {number}" if number else f.stem))[:200],
                    description=str(extra.get("description", ""))[:2000],
                    duration_seconds=mp4_duration(f),
                    size=f.stat().st_size,
                    mime_type="video/mp4",
                ))
            if not eps:
                continue
            poster = next((p for p in sorted(show_dir.iterdir()) if p.stem.lower() in ("poster", "cover")
                           and p.suffix.lower() in POSTER_TYPES), None)
            color = meta.get("color") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(meta.get("color", ""))) else None
            shows.append(DiscoveredShow(
                external_id=show_dir.name,
                title=str(meta.get("title") or show_dir.name)[:200],
                description=str(meta.get("description", ""))[:2000],
                color=color or PALETTE[i % len(PALETTE)],
                has_poster=poster is not None,
                ref={"poster": poster.name} if poster else {},
                episodes=eps,
            ))
        return shows

    async def media_info(self, episode: StoredEpisode) -> MediaInfo:
        path = self._inside(Path(episode.external_id))
        if not path.is_file():
            raise MediaUnavailable("File no longer exists")
        return MediaInfo(size=path.stat().st_size)

    async def open_range(self, episode: StoredEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        path = self._inside(Path(episode.external_id))
        async for chunk in iter_file_range(path, start, end):
            yield chunk

    async def poster(self, show: StoredShow) -> tuple[bytes, str] | None:
        name = show.ref.get("poster")
        if not name:
            return None
        path = self._inside(Path(show.external_id) / name)
        if not path.is_file():
            return None
        return path.read_bytes(), POSTER_TYPES[path.suffix.lower()]
