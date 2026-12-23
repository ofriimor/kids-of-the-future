"""DemoProvider: original, locally generated sample episodes.

Nothing is downloaded from the internet. Each "episode" is rendered on demand by
FFmpeg from its built-in synthetic sources (test patterns, cellular automata,
a procedurally generated chime). The output is created by this project, so
there are no third-party copyright or licensing concerns. FFmpeg itself ships
in the ``imageio-ffmpeg`` wheel (FFmpeg is LGPL/GPL licensed; we only execute it).

"Fetching" an episode = rendering it into the temporary destination path, which
exercises exactly the same lifecycle (temp file -> verify -> rename -> serve ->
delete) that a real remote provider would.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import zlib
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from app.models import ID_PATTERN, Episode, Show
from app.providers.base import ContentProvider, EpisodeUnavailable, ProviderError

log = logging.getLogger(__name__)

# Whitelisted FFmpeg sources. Config values select a key; they are never passed
# to FFmpeg verbatim.
PATTERNS: dict[str, str] = {
    "testsrc2": "testsrc2=size=640x360:rate=25",
    "bars": "smptehdbars=size=640x360:rate=25",
    "cells": "cellauto=size=640x360:rate=25:rule=110",
    "rgb": "rgbtestsrc=size=640x360:rate=25",
    "life": "life=size=640x360:rate=25:mold=10:ratio=0.1:death_color=#1b1464:life_color=#ffd23f",
}


class DemoShowConfig(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    title: str = Field(min_length=1, max_length=120)
    description: str = ""
    color: str = Field("#ffd23f", pattern=r"^#[0-9a-fA-F]{6}$")
    number: int | None = Field(None, ge=0)
    pattern: str = "testsrc2"
    tone_hz: int = Field(440, ge=110, le=1760)
    seasons: int = Field(1, ge=1, le=20)
    episodes_per_season: int = Field(3, ge=1, le=50)
    min_seconds: int = Field(45, ge=1, le=3600)
    max_seconds: int = Field(90, ge=1, le=3600)


class DemoConfig(BaseModel):
    demo_shows: list[DemoShowConfig]


def find_ffmpeg(explicit: str = "") -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() else None
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # pragma: no cover - fallback path
        return shutil.which("ffmpeg")


class DemoProvider(ContentProvider):
    name = "demo"

    def __init__(self, config_path: Path, ffmpeg_path: str = "") -> None:
        self._config_path = config_path
        self._ffmpeg_explicit = ffmpeg_path
        self._shows: dict[str, DemoShowConfig] = {}
        self._episodes: dict[str, Episode] = {}
        self._loaded = False

    @classmethod
    def from_shows(cls, shows: list[DemoShowConfig], episodes: list[Episode], ffmpeg_path: str = "") -> "DemoProvider":
        """A renderer for episodes defined in code instead of a config file."""
        prov = cls(Path("<memory>"), ffmpeg_path)
        prov._shows = {s.id: s for s in shows}
        prov._episodes = {e.id: e for e in episodes}
        prov._loaded = True
        return prov

    # -- catalog -------------------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            cfg = DemoConfig.model_validate(raw)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            raise ProviderError(f"Invalid demo config {self._config_path.name}: {exc}") from exc
        for show in cfg.demo_shows:
            if show.pattern not in PATTERNS:
                raise ProviderError(f"Unknown pattern '{show.pattern}' for show {show.id}")
            self._shows[show.id] = show
            n = 0
            for season in range(1, show.seasons + 1):
                for ep in range(1, show.episodes_per_season + 1):
                    n += 1
                    ep_id = f"{show.id}:s{season:02d}e{ep:02d}"
                    lo, hi = sorted((show.min_seconds, show.max_seconds))
                    duration = lo + zlib.crc32(ep_id.encode()) % (hi - lo + 1)
                    self._episodes[ep_id] = Episode(
                        id=ep_id,
                        show_id=show.id,
                        show_title=show.title,
                        season=season,
                        episode=ep,
                        title="",
                        duration_seconds=float(duration),
                    )
        self._loaded = True

    async def list_shows(self) -> list[Show]:
        self._load()
        return [
            Show(id=s.id, title=s.title, description=s.description, color=s.color, number=s.number)
            for s in self._shows.values()
        ]

    async def list_episodes(self, show_id: str) -> list[Episode]:
        self._load()
        return [e for e in self._episodes.values() if e.show_id == show_id]

    # -- fetch -----------------------------------------------------------------
    def _command(self, ffmpeg: str, episode: Episode, destination: Path) -> list[str]:
        show = self._shows[episode.show_id]
        hue = (episode.season * 97 + episode.episode * 47) % 360
        f = show.tone_hz
        # A soft, procedurally generated "music box" arpeggio (original audio).
        chime = (
            f"aevalsrc=exprs='0.07*exp(-4*mod(t,0.5))*"
            f"sin(2*PI*{f}*pow(2,floor(mod(2*t,4))*4/12)*t)':s=44100"
        )
        return [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", PATTERNS[show.pattern],
            "-f", "lavfi", "-i", chime,
            "-t", str(int(episode.duration_seconds)),
            "-vf", f"hue=h={hue},format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-c:a", "aac", "-b:a", "64k",
            "-movflags", "+faststart",
            "-f", "mp4", str(destination),
        ]

    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        self._load()
        episode = self._episodes.get(episode_id)
        if episode is None:
            raise EpisodeUnavailable(f"Unknown demo episode {episode_id}")
        ffmpeg = find_ffmpeg(self._ffmpeg_explicit)
        if not ffmpeg:
            raise EpisodeUnavailable("FFmpeg not found. Run: pip install imageio-ffmpeg")

        # subprocess.Popen + polling works on every asyncio event loop on Windows
        # (asyncio subprocesses need the Proactor loop, which is not guaranteed).
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            self._command(ffmpeg, episode, destination),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        try:
            while proc.poll() is None:
                await asyncio.sleep(0.2)
                try:
                    if destination.exists() and os.path.getsize(destination) > max_bytes:
                        raise ProviderError("Generated file exceeds the size limit")
                except OSError:
                    pass
            stderr = proc.stderr.read().decode("utf-8", "replace")[-500:] if proc.stderr else ""
            if proc.returncode != 0:
                raise ProviderError(f"FFmpeg exited with code {proc.returncode}: {stderr.strip()}")
        finally:
            if proc.poll() is None:
                proc.kill()
                # Wait so Windows releases the handle on the .part file before cleanup.
                await asyncio.to_thread(proc.wait)
            if proc.stderr:
                proc.stderr.close()
