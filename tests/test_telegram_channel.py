import asyncio

import pytest

from app.channel import ChannelService
from app.cleanup import media_files
from app.providers.telegram_provider import TelegramProvider
from tests.fake_telegram import FakeGateway, standard_script

pytestmark = pytest.mark.anyio


@pytest.fixture
def tg_settings(settings):
    return settings.model_copy(update=dict(
        provider="telegram", telegram_poll_seconds=0.005, telegram_quiet_seconds=0.02,
        telegram_response_timeout_seconds=1.0, telegram_command_interval_seconds=0.0,
        telegram_remux=False, max_file_size_mb=100, max_workspace_mb=1000, schedule_lookahead=4, prefetch_lead_seconds=3600,
    ))


async def run_until(ch: ChannelService, cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await ch.tick()
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_channel_broadcasts_series_in_order_from_telegram(tg_settings, clock):
    gw = FakeGateway(standard_script())
    ch = ChannelService(tg_settings, TelegramProvider(tg_settings, gw), clock)
    await ch.start(run_loop=False)
    await run_until(ch, lambda: ch.status() == "on_air" and not ch.discovering)

    order = [s.episode.show_id for s in ch.scheduler.upcoming]
    # 21 has no episodes -> skipped; 17 18 19 33 55 56 then wrap to 17
    assert order == ["s17", "s18", "s19", "s33"]
    assert ch.live().now.show_title == "או בוי"
    assert ch.live().next.show_title == "אבא מטפלת"
    await run_until(ch, lambda: len(gw.downloads) == 2)  # the next episode gets prefetched
    for _ in range(30):
        await ch.tick()
        await asyncio.sleep(0.005)
    assert len(gw.downloads) == 2  # only current + next, never the rest of the library

    first = ch.videos.for_episode(ch.scheduler.current.episode.id)
    clock.advance(ch.scheduler.current.episode.duration_seconds)
    await run_until(ch, lambda: ch.live().now.show_title == "אבא מטפלת" and ch.status() == "on_air")
    clock.advance(tg_settings.delete_grace_seconds + 1)
    await run_until(ch, lambda: not first.path.exists())
    assert len(media_files(ch.videos.media_dir)) <= 2

    # follow the whole rotation once: after 56 it wraps back to 17
    seen = []
    for _ in range(7):
        seen.append(ch.scheduler.current.episode.show_id)
        clock.advance(ch.scheduler.current.end - clock.now)
        await run_until(ch, lambda: ch.status() == "on_air")
    assert seen == ["s18", "s19", "s33", "s55", "s56", "s17", "s18"]
    await ch.stop()
    assert media_files(ch.videos.media_dir) == []


async def test_waits_for_discovery_instead_of_skipping_ahead(tg_settings, clock):
    gw = FakeGateway(standard_script())
    provider = TelegramProvider(tg_settings, gw)
    gate = asyncio.Event()
    real = provider.list_episodes

    async def slow(show_id):
        if show_id == "s18":
            await gate.wait()  # series 18 discovery is slow
        return await real(show_id)

    provider.list_episodes = slow
    ch = ChannelService(tg_settings, provider, clock)
    await ch.start(run_loop=False)
    await run_until(ch, lambda: ch.scheduler.current is not None)
    assert [s.episode.show_id for s in ch.scheduler.upcoming] == ["s17"]  # does not jump to 19
    gate.set()
    await run_until(ch, lambda: len(ch.scheduler.upcoming) >= 3)
    assert [s.episode.show_id for s in ch.scheduler.upcoming][:3] == ["s17", "s18", "s19"]
    await ch.stop()


async def test_restart_resumes_same_telegram_episode(tg_settings, clock):
    ch = ChannelService(tg_settings, TelegramProvider(tg_settings, FakeGateway(standard_script())), clock)
    await ch.start(run_loop=False)
    await run_until(ch, lambda: ch.status() == "on_air" and not ch.discovering)
    clock.advance(ch.scheduler.current.episode.duration_seconds + 1)  # move to series 18
    await run_until(ch, lambda: ch.status() == "on_air")
    slot = ch.scheduler.current
    await ch.stop()

    clock.advance(300)  # server down 5 minutes; Telegram messages get new ids on rediscovery
    gw2 = FakeGateway(standard_script())
    gw2._next_id = 5000
    ch2 = ChannelService(tg_settings, TelegramProvider(tg_settings, gw2), clock)
    await ch2.start(run_loop=False)
    await run_until(ch2, lambda: ch2.status() == "on_air")
    assert gw2.sent[2] == f"/{slot.episode.show_id[1:]}"  # after the 2 catalog pages: saved series first
    assert ch2.scheduler.current.slot_id == slot.slot_id
    assert ch2.live().now.offset_seconds == pytest.approx(clock.now - slot.start, abs=1)
    await ch2.stop()


async def test_telegram_unavailable_goes_off_air_and_retries(tg_settings, clock):
    ch = ChannelService(tg_settings, TelegramProvider(tg_settings, FakeGateway({})), clock)
    await ch.start(run_loop=False)
    await ch.tick()
    assert ch.status() == "off_air"
    ch.provider.gateway.script = standard_script()  # Telegram reachable again
    clock.advance(tg_settings.off_air_retry_seconds + 1)
    await run_until(ch, lambda: ch.status() == "on_air")
    await ch.stop()


@pytest.mark.skipif(not __import__("app.providers.demo_provider", fromlist=["x"]).find_ffmpeg(),
                    reason="FFmpeg not available")
async def test_estimated_duration_replaced_by_real_one_before_airing(tg_settings, clock, tmp_path):
    from tests.fake_telegram import text, video
    from tests.test_telegram import make_clip

    clip = tmp_path / "clip.mp4"
    await make_clip(clip, ["-c:v", "libx264", "-preset", "ultrafast"], faststart=True)
    script = {"/normal": [text("17. סדרה א\n18. סדרה ב")],
              "/17": [video(1, duration=None), video(2, duration=None)],
              "/18": [video(3, duration=None)]}
    gw = FakeGateway(script, payload=clip.read_bytes())
    ch = ChannelService(tg_settings, TelegramProvider(tg_settings, gw), clock)
    await ch.start(run_loop=False)
    await run_until(ch, lambda: ch.status() == "on_air" and not ch.discovering)
    now = ch.live().now
    assert now.duration_seconds == pytest.approx(3.0, abs=0.1) and not now.duration_estimated
    await run_until(ch, lambda: not ch.live().next.duration_estimated)  # prefetched next corrected too
    assert ch.live().next.start_time == pytest.approx(now.end_time)
    await ch.stop()
