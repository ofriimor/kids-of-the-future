"""AuthorizedHttpProvider: fetch MP4 files from HTTPS URLs you are authorized to use.

Use this for content you own or have a license for (your own hosting, a
licensed CDN, public-domain / Creative Commons files whose license allows your
use). The URLs live in ``config/authorized_sources.json`` (git-ignored by
default; see ``config/authorized_sources.example.json``).

Safety rules enforced here:
* HTTPS only, and every request (including redirects) must target a host in
  ``allowed_hosts``.
* Size limit enforced while streaming; download timeout enforced by the caller.
* URLs are never logged (they may contain access tokens); only hostnames are.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.models import ID_PATTERN, Episode, Show
from app.providers.base import ContentProvider, EpisodeUnavailable, ProviderError

log = logging.getLogger(__name__)


class SourceEpisode(BaseModel):
    season: int = Field(ge=1)
    episode: int = Field(ge=1)
    title: str = ""
    duration_seconds: float = Field(gt=0, le=6 * 3600)
    url: str
    license: str = Field(min_length=1, description="Who authorized this use / license name")

    @field_validator("url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if urlsplit(v).scheme != "https":
            raise ValueError("only https:// URLs are allowed")
        return v


class SourceShow(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    title: str
    description: str = ""
    color: str = Field("#ffd23f", pattern=r"^#[0-9a-fA-F]{6}$")
    number: int | None = Field(None, ge=0)
    episodes: list[SourceEpisode]


class SourcesConfig(BaseModel):
    allowed_hosts: list[str] = Field(min_length=1)
    shows: list[SourceShow]


class AuthorizedHttpProvider(ContentProvider):
    name = "http"

    def __init__(self, config_path: Path) -> None:
        self._config_path = config_path
        self._cfg: SourcesConfig | None = None
        self._episodes: dict[str, tuple[Episode, str]] = {}

    def _load(self) -> SourcesConfig:
        if self._cfg is not None:
            return self._cfg
        try:
            cfg = SourcesConfig.model_validate(json.loads(self._config_path.read_text(encoding="utf-8")))
        except FileNotFoundError as exc:
            raise ProviderError(f"{self._config_path.name} not found (see authorized_sources.example.json)") from exc
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            raise ProviderError(f"Invalid {self._config_path.name}: {exc}") from exc
        hosts = {h.lower() for h in cfg.allowed_hosts}
        for show in cfg.shows:
            for src in show.episodes:
                host = (urlsplit(src.url).hostname or "").lower()
                if host not in hosts:
                    raise ProviderError(f"Host {host} is not in allowed_hosts")
                ep_id = f"{show.id}:s{src.season:02d}e{src.episode:02d}"
                self._episodes[ep_id] = (
                    Episode(
                        id=ep_id,
                        show_id=show.id,
                        show_title=show.title,
                        season=src.season,
                        episode=src.episode,
                        title=src.title,
                        duration_seconds=src.duration_seconds,
                    ),
                    src.url,
                )
        self._cfg = cfg
        return cfg

    async def list_shows(self) -> list[Show]:
        cfg = self._load()
        return [
            Show(id=s.id, title=s.title, description=s.description, color=s.color, number=s.number)
            for s in cfg.shows
        ]

    async def list_episodes(self, show_id: str) -> list[Episode]:
        self._load()
        return [ep for ep, _ in self._episodes.values() if ep.show_id == show_id]

    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        cfg = self._load()
        item = self._episodes.get(episode_id)
        if item is None:
            raise EpisodeUnavailable(f"Unknown episode {episode_id}")
        _, url = item
        allowed = {h.lower() for h in cfg.allowed_hosts}

        async def _check_host(request: httpx.Request) -> None:
            if request.url.scheme != "https" or (request.url.host or "").lower() not in allowed:
                raise EpisodeUnavailable(f"Redirect to disallowed host {request.url.host}")

        written = 0
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                max_redirects=5,
                timeout=httpx.Timeout(30.0, read=60.0),
                event_hooks={"request": [_check_host]},
            ) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code in (401, 403, 404, 410):
                        raise EpisodeUnavailable(f"HTTP {resp.status_code} from {urlsplit(url).hostname}")
                    resp.raise_for_status()
                    declared = int(resp.headers.get("content-length") or 0)
                    if declared > max_bytes:
                        raise EpisodeUnavailable("Remote file exceeds the size limit")
                    with open(destination, "wb") as fh:
                        async for chunk in resp.aiter_bytes(1024 * 1024):
                            written += len(chunk)
                            if written > max_bytes:
                                raise EpisodeUnavailable("Remote file exceeds the size limit")
                            fh.write(chunk)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Download from {urlsplit(url).hostname} failed: {type(exc).__name__}") from exc
