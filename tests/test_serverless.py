"""Serverless (Vercel) mode: clock-based timetable and Telegram range streaming."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.catalog import Catalog, CatalogEpisode, load_catalog_file, save_catalog_file
from app.config import load_settings
from app.models import Show
from app.providers.base import EpisodeUnavailable, ProviderError
from app.serverless import create_serverless_app
from app.timetable import Timetable
from tests.conftest import FakeClock

EPOCH = 1_800_000_000.0
PAYLOAD = bytes(range(256)) * 400  # 102,400 bytes of fake video


def make_catalog(spec: dict[int, int], duration: float = 100.0, **ep_kwargs) -> Catalog:
    shows, eps = [], []
    for num, count in spec.items():
        sid = f"s{num}"
        shows.append(Show(id=sid, title=f"Series {num}", number=num))
        for i in range(1, count + 1):
            eps.append(CatalogEpisode(**{
                "id": f"{sid}:d{num * 1000 + i}", "show_id": sid, "season": 1, "episode": i,
                "duration_seconds": duration + i, "message_id": num * 1000 + i, "doc_id": num * 1000 + i,
                "size": len(PAYLOAD), "mime_type": "video/mp4", **ep_kwargs,
            }))
    return Catalog(epoch=EPOCH, generated_at=EPOCH, shows=shows, episodes=eps)


class FakeStreamer:
    def __init__(self, configured: bool = True, error: Exception | None = None) -> None:
        self.configured = configured
        self.error = error
        self.calls: list[tuple[str, int, int]] = []

    async def open_range(self, ep, start, end):
        self.calls.append((ep.id, start, end))
        if self.error:
            raise self.error

        async def gen():
            for pos in range(start, end + 1, 1000):
                yield PAYLOAD[pos : min(end + 1, pos + 1000)]

        return gen()


# ---------------------------------------------------------------- timetable
def test_series_air_in_number_order_and_wrap():
    tt = Timetable(make_catalog({21: 3, 17: 2, 19: 4}))
    slots = tt.slots(EPOCH, 7)
    assert [ep.show_id for ep, _ in slots] == ["s17", "s19", "s21", "s17", "s19", "s21", "s17"]
    for (a, start_a), (_, start_b) in zip(slots, slots[1:]):
        assert start_b == pytest.approx(start_a + a.duration_seconds)  # back to back


def test_same_answer_at_any_time_on_any_instance():
    cat = make_catalog({1: 5, 2: 3})
    later = EPOCH + 123_456.7
    a = Timetable(cat).slots(later, 4)
    b = Timetable(cat)
    b.slots(EPOCH + 50, 1)  # a different instance with a warm cache
    assert [(e.id, s) for e, s in b.slots(later, 4)] == [(e.id, s) for e, s in a]
    ep, start = a[0]
    assert start <= later < start + ep.duration_seconds


def test_every_episode_plays_before_a_repeat():
    tt = Timetable(make_catalog({1: 6}))
    seen = [ep.id for ep, _ in tt.slots(EPOCH, 18)]
    for cycle in range(3):
        assert len(set(seen[cycle * 6 : cycle * 6 + 6])) == 6
    assert all(a != b for a, b in zip(seen, seen[1:]))


def test_unplayable_episodes_and_empty_series_are_skipped():
    cat = make_catalog({1: 2, 2: 2})
    for ep in cat.episodes:
        if ep.show_id == "s2":
            ep.mime_type = "video/x-matroska"
    tt = Timetable(cat)
    assert {ep.show_id for ep, _ in tt.slots(EPOCH, 6)} == {"s1"}
    assert Timetable(make_catalog({})).slots(EPOCH, 3) == []


def test_catalog_file_round_trip(tmp_path):
    cat = make_catalog({33: 2})
    save_catalog_file(cat, tmp_path / "catalog.json")
    assert load_catalog_file(tmp_path / "catalog.json") == cat
    assert load_catalog_file(tmp_path / "missing.json") is None


# ---------------------------------------------------------------- API
@pytest.fixture
def clock():
    return FakeClock(EPOCH + 30)


def make_client(settings, clock, catalog=None, streamer=None):
    app = create_serverless_app(settings, catalog=catalog or make_catalog({17: 2, 18: 2}),
                                streamer=streamer or FakeStreamer(), clock=clock)
    return TestClient(app)


def test_live_follows_the_clock(settings, clock):
    c = make_client(settings, clock)
    live = c.get("/api/channel/live").json()
    assert live["status"] == "on_air" and live["now"]["show_id"] == "s17"
    assert live["now"]["offset_seconds"] == pytest.approx(30)
    assert live["now"]["media"]["url"].startswith("/api/media/s17-d")
    assert live["next"]["show_id"] == "s18"
    clock.advance(live["now"]["duration_seconds"])
    assert c.get("/api/channel/live").json()["now"]["show_id"] == "s18"
    sched = c.get("/api/channel/schedule").json()["slots"]
    assert len(sched) == settings.schedule_lookahead
    assert c.get("/health").json()["catalog_episodes"] == 4
    assert {s["id"] for s in c.get("/api/shows").json()["shows"]} == {"s17", "s18"}


def test_off_air_without_catalog_or_login(settings, clock):
    empty = Catalog(epoch=0, generated_at=0, shows=[], episodes=[])
    live = make_client(settings, clock, catalog=empty).get("/api/channel/live").json()
    assert live["status"] == "off_air" and live["message"]
    live = make_client(settings, clock, streamer=FakeStreamer(configured=False)).get("/api/channel/live").json()
    assert live["status"] == "off_air"


def test_media_ranges_are_capped_and_exact(settings, clock):
    settings.serverless_range_mb = 1
    streamer = FakeStreamer()
    c = make_client(settings, clock, streamer=streamer)
    url = c.get("/api/channel/live").json()["now"]["media"]["url"]

    r = c.get(url, headers={"Range": "bytes=100-299"})
    assert r.status_code == 206 and r.content == PAYLOAD[100:300]
    assert r.headers["content-range"] == f"bytes 100-299/{len(PAYLOAD)}"

    r = c.get(url, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == PAYLOAD[1000:]

    r = c.head(url)
    assert r.status_code == 200 and r.headers["content-length"] == str(len(PAYLOAD))
    assert c.get(url, headers={"Range": f"bytes={len(PAYLOAD)}-"}).status_code == 416
    assert c.get("/api/media/nope").status_code == 404
    assert c.get("/api/media/..%2Fapp%2Fmain.py").status_code == 404


def test_media_errors(settings, clock):
    c = make_client(settings, clock, streamer=FakeStreamer(error=ProviderError("down")))
    url = c.get("/api/channel/live").json()["now"]["media"]["url"]
    r = c.get(url, headers={"Range": "bytes=0-"})
    assert r.status_code == 503 and r.headers["retry-after"] == "3"
    c = make_client(settings, clock, streamer=FakeStreamer(error=EpisodeUnavailable("gone")))
    assert c.get(url, headers={"Range": "bytes=0-"}).status_code == 404


def test_serverless_turns_on_by_itself_on_vercel(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    assert load_settings().serverless is True
    monkeypatch.delenv("VERCEL")
    monkeypatch.delenv("RKTV_SERVERLESS", raising=False)
    assert load_settings().serverless is False


# ---------------------------------------------------------------- Telegram streamer
class _Doc:
    def __init__(self, doc_id):
        self.id = doc_id


class _Msg:
    def __init__(self, doc_id):
        self.document = _Doc(doc_id)


class _Iter:
    def __init__(self, data, offset, request_size):
        self.data, self.pos, self.step = data, offset, request_size
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.pos >= len(self.data):
            raise StopAsyncIteration
        chunk = self.data[self.pos : self.pos + self.step]
        self.pos += self.step
        return chunk

    async def close(self):
        self.closed = True


class _Client:
    def __init__(self, data, doc_id):
        self.data, self.doc_id = data, doc_id
        self.offsets: list[int] = []

    async def get_messages(self, bot, ids):
        return _Msg(self.doc_id)

    def iter_download(self, doc, *, offset, request_size, file_size):
        assert offset % request_size == 0  # Telegram only accepts aligned offsets
        self.offsets.append(offset)
        return _Iter(self.data, offset, request_size)


class _Gateway:
    def __init__(self, client):
        self.client, self.bot = client, "bot"

    async def _guard(self, awaitable):
        return await awaitable


@pytest.mark.anyio
@pytest.mark.parametrize("start,end", [(0, 99), (5, 5), (4000, 9999), (1023, 1024), (0, len(PAYLOAD) - 1)])
async def test_streamer_slices_aligned_blocks(settings, monkeypatch, start, end):
    from app import telegram_stream

    monkeypatch.setattr(telegram_stream, "BLOCK", 1024)
    cat = make_catalog({1: 1})
    ep = cat.episodes[0]
    client = _Client(PAYLOAD, ep.doc_id)
    streamer = telegram_stream.TelegramStreamer(settings, cat)

    async def connected():
        return _Gateway(client)

    monkeypatch.setattr(streamer, "_connected", connected)
    body = b"".join([chunk async for chunk in await streamer.open_range(ep, start, end)])
    assert body == PAYLOAD[start : end + 1]
    assert client.offsets == [start - start % 1024]


def test_season_picker_buttons_are_found_in_order():
    from app.providers.telegram_parsing import BotMessage
    from app.providers.telegram_provider import season_buttons

    picker = BotMessage(id=1, text="בחר עונה", buttons=["עונה 2", "עונה 1", "עונה 3", "Go Back"])
    menu = BotMessage(id=2, text="עונה 1", buttons=["💡 להסבר על הרובוט לחץ כאן 💡"])
    assert season_buttons([picker]) == [("עונה 1", 1), ("עונה 2", 2), ("עונה 3", 3)]
    assert season_buttons([menu]) == []
