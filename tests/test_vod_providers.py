"""The built-in VOD providers: mock, local folder, Telegram channel."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from app.vod.config import ProviderConfig, VodConfigError, load_vod_config
from app.vod.models import StoredEpisode, StoredShow
from app.vod.providers import build_vod_provider
from app.vod.providers.base import MediaUnavailable, ProviderContext
from app.vod.providers.local_folder import parse_episode_name
from app.vod.providers.telegram_channel import TelegramChannelProvider, caption_show, caption_title
from tests.conftest import FAKE_MP4


def ctx(settings, tmp_path) -> ProviderContext:
    return ProviderContext(settings=settings, cache_dir=tmp_path / "cache")


def stored_ep(d, **kw) -> StoredEpisode:
    base = dict(id="x", show_id="s", provider_id="p", external_id=d.external_id, season=d.season, number=d.number,
                title=d.title, description=d.description, duration_seconds=d.duration_seconds, size=d.size,
                mime_type=d.mime_type, interactive=d.interactive, expires_at=d.expires_at, ref=d.ref,
                status="active", available=True, first_seen=0, last_seen=0)
    base.update(kw)
    return StoredEpisode(**base)


async def collect(gen) -> bytes:
    return b"".join([c async for c in gen])


# ---------------------------------------------------------------- config
def test_shipped_vod_config_is_valid():
    cfg = load_vod_config(Path(__file__).parent.parent / "config" / "vod.json")
    assert cfg is not None and {p.type for p in cfg.providers} == {"mock", "local_folder", "telegram_channel"}
    assert [p.id for p in cfg.providers if p.enabled] == ["samples"]


def test_vod_config_rejects_duplicates(tmp_path):
    f = tmp_path / "vod.json"
    f.write_text(json.dumps({"providers": [{"id": "a", "type": "mock"}, {"id": "a", "type": "mock"}]}))
    with pytest.raises(VodConfigError):
        load_vod_config(f)
    assert load_vod_config(tmp_path / "missing.json") is None


def test_unknown_provider_type(settings, tmp_path):
    with pytest.raises(ValueError):
        build_vod_provider(ProviderConfig(id="x", type="nope"), ctx(settings, tmp_path))


# ---------------------------------------------------------------- mock
@pytest.mark.anyio
async def test_mock_discovers_and_renders(settings, tmp_path):
    prov = build_vod_provider(ProviderConfig(id="m", type="mock", options={
        "shows": [{"id": "one", "title": "אחת", "pattern": "bars", "seasons": 1, "episodes_per_season": 3}],
        "min_seconds": 5, "max_seconds": 5, "interactive_every": 2, "expiring_hours": 1}), ctx(settings, tmp_path))
    [show] = await prov.discover()
    assert [e.number for e in show.episodes] == [1, 2, 3]
    assert [e.interactive for e in show.episodes] == [False, True, False]
    assert show.episodes[-1].expires_at is not None and show.episodes[0].expires_at is None

    ep = stored_ep(show.episodes[0])
    info = await prov.media_info(ep)  # renders a real 5 s MP4 with FFmpeg
    head = await collect(prov.open_range(ep, 0, 15))
    assert info.size > 1000 and head[4:8] == b"ftyp"
    svg, ctype = await prov.poster(StoredShow(id="s", provider_id="m", external_id="one", title="<b>אחת</b>",
                                              description="", color="#123456", sort_key="", has_poster=True,
                                              ref={}, status="active", available=True, first_seen=0, last_seen=0))
    assert ctype == "image/svg+xml" and b"&lt;b&gt;" in svg and b"<b>" not in svg  # title is escaped

    step = await prov.access_step(stored_ep(show.episodes[1]), "abc")
    assert step.url == "/vod/sponsor/abc" and step.min_wait_seconds == 10
    assert not await prov.verify_access(stored_ep(show.episodes[1]), {"opened_at": None})


# ---------------------------------------------------------------- local folder
@pytest.mark.parametrize("rel,expected", [
    ("Show S02E05.mp4", (2, 5)),
    ("Season 3/פרק 7.mp4", (3, 7)),
    ("עונה 2/04 - Pilot.mp4", (2, 4)),
    ("S01/Episode 12.mp4", (1, 12)),
    ("bonus.mp4", (None, None)),
])
def test_episode_names(rel, expected):
    assert parse_episode_name(Path(rel)) == expected


@pytest.mark.anyio
async def test_local_folder(settings, tmp_path):
    root = tmp_path / "lib"
    (root / "My Show" / "Season 2").mkdir(parents=True)
    (root / "My Show" / "Season 1").mkdir()
    (root / "My Show" / "Season 1" / "פרק 1.mp4").write_bytes(FAKE_MP4)
    (root / "My Show" / "Season 2" / "My Show S02E01.mp4").write_bytes(FAKE_MP4)
    (root / "My Show" / "notes.txt").write_text("not a video")
    (root / "My Show" / "poster.png").write_bytes(b"\x89PNG fake")
    (root / "My Show" / "show.json").write_text(json.dumps({"title": "התוכנית שלי", "color": "#ff7a1a"}))
    (root / "My Show" / "episodes.json").write_text(json.dumps({"Season 1/פרק 1.mp4": {"title": "ההתחלה"}}))
    (root / "Empty").mkdir()

    prov = build_vod_provider(ProviderConfig(id="lib", type="local_folder", options={"root": str(root)}),
                              ctx(settings, tmp_path))
    [show] = await prov.discover()
    assert show.title == "התוכנית שלי" and show.color == "#ff7a1a" and show.has_poster
    assert [(e.season, e.number, e.title) for e in sorted(show.episodes, key=lambda e: e.season)] == [
        (1, 1, "ההתחלה"), (2, 1, "פרק 1")]

    ep = stored_ep(show.episodes[0])
    assert await collect(prov.open_range(ep, 2, 9)) == FAKE_MP4[2:10]
    assert (await prov.media_info(ep)).size == len(FAKE_MP4)
    with pytest.raises(MediaUnavailable):  # path traversal
        await prov.media_info(stored_ep(show.episodes[0], external_id="../../secret.mp4"))


# ---------------------------------------------------------------- Telegram channel
@pytest.mark.parametrize("caption,show,title", [
    ("#pixel_adventures עונה 2 פרק 3\nThe pilot", "pixel_adventures", "The pilot"),
    ("#גן_החיים פרק 1", "גן_החיים", ""),
    ("no tag here", None, ""),
])
def test_caption_parsing(caption, show, title):
    assert caption_show(caption, "hashtag") == show
    assert caption_title(caption) == title
    assert caption_show("My Show | S01E02", "caption") == "My Show"


class _File:
    def __init__(self, size, duration):
        self.size, self.duration = size, duration


class _Doc:
    def __init__(self, doc_id, mime="video/mp4"):
        self.id, self.mime_type = doc_id, mime


class _Msg:
    def __init__(self, mid, caption, mime="video/mp4", ttl=None):
        self.id, self.message, self.ttl_period = mid, caption, ttl
        self.document = _Doc(1000 + mid, mime)
        self.file = _File(len(FAKE_MP4), 1500)
        self.date = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)


class _Client:
    def __init__(self, msgs):
        self.msgs = {m.id: m for m in msgs}

    async def get_entity(self, ref):
        return "channel"

    async def iter_messages(self, entity, limit):
        for m in sorted(self.msgs.values(), key=lambda m: -m.id)[:limit]:
            yield m

    async def get_messages(self, entity, ids):
        return self.msgs.get(ids)


class _Gateway:
    def __init__(self, client):
        self.client = client

    async def start(self):
        pass

    async def _guard(self, awaitable):
        return await awaitable

    async def close(self):
        pass


@pytest.mark.anyio
async def test_telegram_channel_discovery(settings, tmp_path):
    msgs = [
        _Msg(1, "#robots פרק 2"),
        _Msg(2, "#robots פרק 1\nHello"),
        _Msg(3, "#robots עונה 2 פרק 1", ttl=86400),
        _Msg(4, "#other S01E01", mime="video/x-matroska"),  # not browser-playable: skipped
        _Msg(5, "no hashtag"),
    ]
    cfg = ProviderConfig(id="ch", type="telegram_channel", options={"channel": "@mine", "show_titles": {"robots": "רובוטים"}})
    prov = TelegramChannelProvider(cfg, ctx(settings, tmp_path), gateway=_Gateway(_Client(msgs)))
    [show] = await prov.discover()
    assert show.title == "רובוטים"
    assert [(e.season, e.number, e.title) for e in show.episodes] == [(1, 1, "Hello"), (1, 2, "פרק 2"), (2, 1, "פרק 1")]
    assert show.episodes[2].expires_at == msgs[2].date.timestamp() + 86400
    assert show.episodes[0].ref == {"msg_id": 2, "doc_id": 1002}

    # A deleted post makes the episode unavailable
    prov.gateway.client.msgs.pop(2)
    with pytest.raises(MediaUnavailable):
        await prov.media_info(stored_ep(show.episodes[0]))
