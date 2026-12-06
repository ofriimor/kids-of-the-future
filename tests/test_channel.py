import asyncio

import pytest

from app.channel import ChannelService
from app.cleanup import media_files
from app.models import MediaState
from tests.conftest import FakeProvider, make_episodes

pytestmark = pytest.mark.anyio


async def settle(ch: ChannelService, rounds: int = 20) -> None:
    """Tick until background downloads have had a chance to finish."""
    for _ in range(rounds):
        await ch.tick()
        await asyncio.sleep(0.01)


async def test_goes_on_air_prefetches_next_and_transitions(settings, clock):
    prov = FakeProvider(make_episodes({"a": 2, "b": 2}, duration=60))
    ch = ChannelService(settings, prov, clock)
    await ch.start(run_loop=False)
    await settle(ch)
    assert ch.status() == "on_air"
    cur, nxt = ch.scheduler.current, ch.scheduler.next
    cur_entry = ch.videos.for_episode(cur.episode.id)
    nxt_entry = ch.videos.for_episode(nxt.episode.id)
    assert cur_entry.state == MediaState.PLAYING
    assert nxt_entry.state == MediaState.READY  # prefetched before current ends
    assert len(media_files(ch.videos.media_dir)) == 2  # only current + next exist

    clock.advance(cur.episode.duration_seconds)  # current episode ends
    await settle(ch, 3)
    assert ch.scheduler.current.slot_id == nxt.slot_id
    assert nxt_entry.state == MediaState.PLAYING
    assert cur_entry.state == MediaState.FINISHED and cur_entry.path.exists()

    clock.advance(settings.delete_grace_seconds + 1)
    await settle(ch, 5)
    assert not cur_entry.path.exists()  # deleted after the grace period
    assert len(media_files(ch.videos.media_dir)) <= 2
    await ch.stop()
    assert media_files(ch.videos.media_dir) == []


async def test_new_viewer_joins_at_live_position(settings, clock):
    ch = ChannelService(settings, FakeProvider(make_episodes({"a": 2, "b": 1}, duration=1500)), clock)
    await ch.start(run_loop=False)
    await settle(ch)
    start = ch.scheduler.current.start
    clock.advance(12 * 60)
    await ch.tick()
    live = ch.live()
    assert live.now.start_time == start
    assert live.now.offset_seconds == pytest.approx(720.0)
    await ch.stop()


async def test_standby_holds_clock_until_media_ready(settings, clock):
    gate = asyncio.Event()
    ch = ChannelService(settings, FakeProvider(gate=gate), clock)
    await ch.start(run_loop=False)
    await ch.tick()
    assert ch.status() == "standby"
    assert ch.live().now.media is None
    clock.advance(30)  # slow download
    await ch.tick()
    assert ch.scheduler.current.start == clock.now  # viewers don't miss the beginning
    gate.set()
    await settle(ch)
    assert ch.status() == "on_air"
    assert ch.live().now.offset_seconds == 0.0
    await ch.stop()


async def test_failed_current_episode_is_skipped(settings, clock):
    eps = make_episodes({"a": 2, "b": 2})
    prov = FakeProvider(eps, fail_ids={e.id for e in eps[:1]})
    ch = ChannelService(settings, prov, clock)
    await ch.start(run_loop=False)
    await settle(ch, 40)
    assert ch.status() == "on_air"
    assert ch.scheduler.current.episode.id != eps[0].id
    await ch.stop()


async def test_failed_prefetch_is_replaced(settings, clock):
    eps = make_episodes({"a": 3, "b": 3})
    ch = ChannelService(settings, FakeProvider(eps), clock)
    await ch.start(run_loop=False)
    bad_next = ch.scheduler.upcoming[1].episode.id if ch.scheduler.upcoming else None
    ch.provider.fail_ids = {bad_next} if bad_next else set()
    await settle(ch, 40)
    assert ch.scheduler.next.episode.id != bad_next
    await ch.stop()


async def test_everything_failing_goes_off_air_without_infinite_retries(settings, clock):
    eps = make_episodes({"a": 3, "b": 3})
    prov = FakeProvider(eps, fail_ids={e.id for e in eps})
    ch = ChannelService(settings, prov, clock)
    await ch.start(run_loop=False)
    await settle(ch, 60)
    assert ch.status() == "off_air"
    calls = len(prov.fetch_calls)
    await settle(ch, 30)
    assert len(prov.fetch_calls) == calls  # backing off, not hammering the provider
    assert ch.live().message
    await ch.stop()


async def test_empty_catalog_and_provider_outage(settings, clock):
    prov = FakeProvider(catalog_error=True)
    ch = ChannelService(settings, prov, clock)
    await ch.start(run_loop=False)
    await ch.tick()
    assert ch.status() == "off_air"
    prov.catalog_error = False
    clock.advance(settings.off_air_retry_seconds + 1)
    await settle(ch)
    assert ch.status() == "on_air"  # recovered once the provider came back
    await ch.stop()


async def test_server_restart_resumes_same_broadcast(settings, clock):
    eps = make_episodes({"a": 2, "b": 2}, duration=600)
    ch = ChannelService(settings, FakeProvider(eps), clock)
    await ch.start(run_loop=False)
    await settle(ch)
    slot = ch.scheduler.current
    await ch.stop()  # e.g. uvicorn --reload restart
    assert media_files(ch.videos.media_dir) == []

    clock.advance(90)
    ch2 = ChannelService(settings, FakeProvider(eps), clock)
    await ch2.start(run_loop=False)
    await settle(ch2)
    assert ch2.scheduler.current.slot_id == slot.slot_id
    assert ch2.live().now.offset_seconds == pytest.approx(90.0, abs=0.5)
    assert ch2.status() == "on_air"
    await ch2.stop()


async def test_corrupt_state_file_is_ignored(settings, clock):
    settings.workspace_dir.mkdir(parents=True)
    (settings.workspace_dir / ".retro-kids-tv-workspace").write_text("x")
    settings.state_file.write_text("{not json", encoding="utf-8")
    ch = ChannelService(settings, FakeProvider(), clock)
    await ch.start(run_loop=False)
    await settle(ch)
    assert ch.status() == "on_air"
    await ch.stop()
