import asyncio
import json

import pytest

from app.providers.base import EpisodeUnavailable, ProviderError
from app.providers.demo_provider import DemoProvider, find_ffmpeg

pytestmark = pytest.mark.anyio


def write_config(tmp_path, **show):
    cfg = {"demo_shows": [{"id": "t", "title": "בדיקה", "pattern": "bars", "seasons": 1,
                           "episodes_per_season": 2, "min_seconds": 2, "max_seconds": 2, **show}]}
    path = tmp_path / "shows.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


async def test_catalog_is_deterministic(tmp_path):
    p = DemoProvider(write_config(tmp_path))
    shows = await p.list_shows()
    eps = await p.list_episodes("t")
    assert shows[0].title == "בדיקה"
    assert [e.id for e in eps] == ["t:s01e01", "t:s01e02"]
    assert all(e.duration_seconds == 2 for e in eps)


async def test_rejects_unknown_pattern(tmp_path):
    with pytest.raises(ProviderError):
        await DemoProvider(write_config(tmp_path, pattern="; rm -rf /")).list_shows()


async def test_unknown_episode(tmp_path):
    with pytest.raises(EpisodeUnavailable):
        await DemoProvider(write_config(tmp_path)).fetch_episode("nope", tmp_path / "x.part", max_bytes=10**7)


@pytest.mark.skipif(not find_ffmpeg(), reason="FFmpeg not available")
async def test_generates_real_playable_mp4(tmp_path):
    dest = tmp_path / "ep.part"
    await asyncio.wait_for(
        DemoProvider(write_config(tmp_path)).fetch_episode("t:s01e01", dest, max_bytes=10**8), 60
    )
    data = dest.read_bytes()
    assert data[4:8] == b"ftyp"
    assert b"moov" in data[:4096]  # +faststart: metadata at the front, seekable while streaming
