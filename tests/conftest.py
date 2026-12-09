"""Test fixtures.

Test media is a tiny synthetic byte string that starts with a valid MP4
``ftyp`` box header. It is generated in code (no third-party content). A real
playable MP4 is only produced in test_demo_provider.py, by FFmpeg, locally.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import Settings
from app.models import Episode, Show
from app.providers.base import ContentProvider, EpisodeUnavailable, ProviderError

FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(range(256)) * 64  # 16 KiB + header


def make_episodes(shows: dict[str, int], duration: float = 60.0) -> list[Episode]:
    eps = []
    for show_id, count in shows.items():
        for i in range(1, count + 1):
            eps.append(
                Episode(
                    id=f"{show_id}:s01e{i:02d}",
                    show_id=show_id,
                    show_title=f"Show {show_id}",
                    season=1,
                    episode=i,
                    title=f"Episode {i}",
                    duration_seconds=duration,
                )
            )
    return eps


class FakeProvider(ContentProvider):
    name = "fake"

    def __init__(
        self,
        episodes: list[Episode] | None = None,
        *,
        fail_ids: set[str] | None = None,
        unavailable_ids: set[str] | None = None,
        payload: bytes = FAKE_MP4,
        gate: asyncio.Event | None = None,
        catalog_error: bool = False,
    ) -> None:
        self.episodes = episodes if episodes is not None else make_episodes({"a": 3, "b": 3, "c": 2})
        self.fail_ids = fail_ids or set()
        self.unavailable_ids = unavailable_ids or set()
        self.payload = payload
        self.gate = gate
        self.catalog_error = catalog_error
        self.fetch_calls: list[str] = []

    async def list_shows(self) -> list[Show]:
        if self.catalog_error:
            raise ProviderError("catalog down")
        seen: dict[str, Show] = {}
        for e in self.episodes:
            seen.setdefault(e.show_id, Show(id=e.show_id, title=e.show_title))
        return list(seen.values())

    async def list_episodes(self, show_id: str) -> list[Episode]:
        return [e for e in self.episodes if e.show_id == show_id]

    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        self.fetch_calls.append(episode_id)
        # Write half, (optionally) wait, then write the rest: lets tests observe
        # the in-progress .part file.
        half = len(self.payload) // 2
        destination.write_bytes(self.payload[:half])
        if self.gate is not None:
            await self.gate.wait()
        await asyncio.sleep(0)
        if episode_id in self.unavailable_ids:
            raise EpisodeUnavailable("gone")
        if episode_id in self.fail_ids:
            raise ProviderError("network down")
        with open(destination, "ab") as fh:
            fh.write(self.payload[half:])


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        workspace_dir=tmp_path / "workspace",
        max_file_size_mb=5,
        max_workspace_mb=100,
        min_free_disk_mb=0,
        delete_grace_seconds=5,
        download_timeout_seconds=5,
        download_retries=1,
        retry_backoff_seconds=0.01,
        prefetch_lead_seconds=1000,
        tick_interval_seconds=0.05,
        failure_cooldown_seconds=300,
        max_consecutive_failures=4,
        off_air_retry_seconds=30,
        random_seed=7,
        max_range_chunk_mb=1,
        vod_enabled=False,
        vod_db=tmp_path / "vod.sqlite3",
        converted_dir=tmp_path / "converted",
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
