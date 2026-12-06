import asyncio

import pytest

from app.config import Settings
from app.providers.base import EpisodeUnavailable, ProviderError
from app.providers.demo_provider import find_ffmpeg
from app.providers.telegram_parsing import (
    caption_title,
    find_next_pages,
    parse_catalog,
    parse_season_episode,
)
from app.providers.telegram_provider import TelegramProvider
from tests.fake_telegram import FakeGateway, standard_script, text, video

pytestmark = pytest.mark.anyio


@pytest.fixture
def tg_settings(settings) -> Settings:
    return settings.model_copy(update=dict(
        provider="telegram",
        telegram_poll_seconds=0.005,
        telegram_quiet_seconds=0.03,
        telegram_response_timeout_seconds=1.0,
        telegram_command_interval_seconds=0.0,
        telegram_remux=False,
        max_file_size_mb=100,
    ))


async def provider_with(tg_settings, script=None, **kw):
    gw = FakeGateway(standard_script() if script is None else script, **kw)
    return TelegramProvider(tg_settings, gw), gw


# ------------------------------------------------------------------ parsing
def test_parse_catalog_formats():
    texts = [
        "בחרו סדרה:\n17. או בוי\n/18 אבא מטפלת\nאילת - /19\n20) ארץ לעולם לא /20",
        "דף הבא: /normal__page2\n53. הבאר\n55. כרמאל",
    ]
    assert parse_catalog(texts) == [
        (17, "או בוי"), (18, "אבא מטפלת"), (19, "אילת"), (20, "ארץ לעולם לא"), (53, "הבאר"), (55, "כרמאל"),
    ]


def test_parse_catalog_ignores_noise():
    assert parse_catalog(["שלום!\n2024\n/33__page2\n\n   \n- -"]) == []


def test_pagination_detection():
    assert find_next_pages(["דף הבא: /33__page2", "/33__page3 /34__page9"], "33") == [2, 3]
    assert find_next_pages(["/333__page2"], "33") == []


def test_season_episode_and_title():
    assert parse_season_episode("מחנה אבא עונה 2 פרק 7") == (2, 7)
    assert parse_season_episode("S03E12 - חלק ב") == (3, 12)
    assert parse_season_episode("פרק 4") == (None, 4)
    assert parse_season_episode("") == (None, None)
    assert caption_title("\n  מחנה אבא - פרק 3 /33\nעוד שורה") == "מחנה אבא - פרק 3"


# ------------------------------------------------------------------ catalog
async def test_catalog_follows_pagination_and_keeps_gaps(tg_settings):
    p, gw = await provider_with(tg_settings)
    shows = await p.list_shows()
    assert [(s.number, s.title) for s in shows] == [
        (17, "או בוי"), (18, "אבא מטפלת"), (19, "אילת"), (21, "בת השוטר"),
        (33, "מחנה אבא"), (55, "כרמאל"), (56, "השמיניה"),
    ]
    assert gw.sent == ["/normal", "/normal__page2"]


async def test_no_answer_from_bot(tg_settings):
    p, _ = await provider_with(tg_settings, script={})
    with pytest.raises(ProviderError, match="did not answer"):
        await p.list_shows()


# ----------------------------------------------------------------- episodes
async def test_episodes_follow_pages_with_loop_guard(tg_settings):
    p, gw = await provider_with(tg_settings)
    await p.list_shows()
    eps = await p.list_episodes("s33")
    assert gw.sent[-3:] == ["/33", "/33__page2", "/33__page3"]  # page2 not requested twice
    assert len(eps) == 5
    assert [(e.season, e.episode) for e in eps if not e.duration_estimated] == [(1, 1), (1, 2), (1, 3), (2, 1)]
    est = [e for e in eps if e.duration_estimated]
    assert len(est) == 1 and est[0].duration_seconds == 1500  # median of the series' known durations
    assert p.last_report.estimated_duration == 1
    assert all(e.id.startswith("s33:d") for e in eps)  # ids from stable document ids
    assert not gw.downloads  # discovery never downloads


async def test_page_limit(tg_settings):
    script = {"/normal": [text("40. סדרה")]}
    for k in range(1, 50):
        cmd = "/40" if k == 1 else f"/40__page{k}"
        script[cmd] = [video(4000 + k), text(f"דף הבא: /40__page{k + 1}")]
    p, gw = await provider_with(tg_settings.model_copy(update={"telegram_max_pages": 5}), script)
    await p.list_shows()
    eps = await p.list_episodes("s40")
    assert len(eps) == 5 and len(gw.sent) == 1 + 5


async def test_duplicates_and_empty_series(tg_settings):
    p, _ = await provider_with(tg_settings)
    await p.list_shows()
    assert len(await p.list_episodes("s56")) == 1
    assert await p.list_episodes("s21") == []
    with pytest.raises(EpisodeUnavailable):
        await p.list_episodes("s999")


async def test_flood_wait_short_is_honored_long_is_error(tg_settings):
    p, gw = await provider_with(tg_settings.model_copy(update={"telegram_flood_wait_max_seconds": 0.5}))
    gw.flood_once["/normal"] = 0.0
    assert await p.list_shows()  # retried after the short wait
    p2, gw2 = await provider_with(tg_settings.model_copy(update={"telegram_flood_wait_max_seconds": 0.5}))
    gw2.flood_once["/normal"] = 3600
    with pytest.raises(ProviderError, match="rate limit"):
        await p2.list_shows()


async def test_commands_never_interleave(tg_settings):
    p, gw = await provider_with(tg_settings)
    await p.list_shows()
    a, b = await asyncio.gather(p.list_episodes("s17"), p.list_episodes("s18"))
    assert len(a) == 2 and len(b) == 3  # each reply attributed to the right series


# ---------------------------------------------------------------- downloads
async def test_download_one_selected_episode(tg_settings, tmp_path):
    p, gw = await provider_with(tg_settings)
    await p.list_shows()
    ep = (await p.list_episodes("s17"))[0]
    dest = tmp_path / "x.part"
    await p.fetch_episode(ep.id, dest, max_bytes=10**8)
    assert dest.read_bytes()[4:8] == b"ftyp"
    assert len(gw.downloads) == 1
    assert not (tmp_path / "x.part.raw").exists()


async def test_vanished_message_triggers_rediscovery(tg_settings, tmp_path):
    p, gw = await provider_with(tg_settings)
    await p.list_shows()
    ep = (await p.list_episodes("s17"))[0]
    gw.deleted.update(mid for mid, out, m in gw.history if m.video and m.video.doc_id == 1701)
    await p.fetch_episode(ep.id, tmp_path / "y.part", max_bytes=10**8)
    assert gw.sent.count("/17") == 2  # asked again, found the same file under a new message
    assert (tmp_path / "y.part").exists()


async def test_oversized_episode(tg_settings, tmp_path):
    p, _ = await provider_with(tg_settings)
    await p.list_shows()
    ep = (await p.list_episodes("s17"))[0]
    with pytest.raises(EpisodeUnavailable):
        await p.fetch_episode(ep.id, tmp_path / "z.part", max_bytes=10)
    assert not list(tmp_path.iterdir())


# ------------------------------------------------- real FFmpeg conversions
FFMPEG = find_ffmpeg()
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="FFmpeg not available")


async def make_clip(path, vcodec: list[str], faststart: bool) -> None:
    from app.providers.ffmpeg_util import run_ffmpeg

    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=f=440",
            "-t", "3", *vcodec, "-c:a", "aac", "-pix_fmt", "yuv420p"]
    if faststart:
        args += ["-movflags", "+faststart"]
    code, err = await run_ffmpeg(args + ["-f", "mp4", str(path)], 60)
    assert code == 0, err


@needs_ffmpeg
async def test_h264_is_remuxed_with_faststart(tg_settings, tmp_path):
    src = tmp_path / "src.mp4"
    await make_clip(src, ["-c:v", "libx264", "-preset", "ultrafast"], faststart=False)
    raw = src.read_bytes()
    if raw.find(b"moov") < raw.find(b"mdat"):
        # Some FFmpeg builds write the index first even without +faststart;
        # the conversion is still checked below, just not the "before" state.
        pass
    p, _ = await provider_with(tg_settings.model_copy(update={"telegram_remux": True}), payload=src.read_bytes())
    await p.list_shows()
    ep = (await p.list_episodes("s19"))[0]
    dest = tmp_path / "out.part"
    await p.fetch_episode(ep.id, dest, max_bytes=10**8)
    data = dest.read_bytes()
    assert data.find(b"moov") < data.find(b"mdat")  # index moved to the front: instant seeking


@needs_ffmpeg
async def test_incompatible_codec_is_transcoded_or_rejected(tg_settings, tmp_path):
    from app.providers.ffmpeg_util import probe

    src = tmp_path / "src.mp4"
    await make_clip(src, ["-c:v", "mpeg4"], faststart=False)  # not playable in Chrome
    s = tg_settings.model_copy(update={"telegram_remux": True})
    p, _ = await provider_with(s, payload=src.read_bytes())
    await p.list_shows()
    ep = (await p.list_episodes("s19"))[0]
    dest = tmp_path / "out.part"
    await p.fetch_episode(ep.id, dest, max_bytes=10**8)
    assert (await probe(FFMPEG, dest)).video == "h264"

    p2, _ = await provider_with(s.model_copy(update={"telegram_transcode": False}), payload=src.read_bytes())
    await p2.list_shows()
    ep2 = (await p2.list_episodes("s19"))[0]
    with pytest.raises(EpisodeUnavailable, match="not browser-compatible"):
        await p2.fetch_episode(ep2.id, tmp_path / "no.part", max_bytes=10**8)


@needs_ffmpeg
async def test_mp4_duration_reader(tmp_path):
    from app.mp4info import mp4_duration

    for faststart in (True, False):
        clip = tmp_path / f"c{faststart}.mp4"
        await make_clip(clip, ["-c:v", "libx264", "-preset", "ultrafast"], faststart=faststart)
        assert mp4_duration(clip) == pytest.approx(3.0, abs=0.1)
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\0" * 100)
    assert mp4_duration(junk) is None
