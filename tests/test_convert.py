"""Browser-ready copies of episodes that aren't MP4 (app.converted, app.media_convert)."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.catalog import Catalog, CatalogEpisode, load_catalog_file, save_catalog_file
from app.converted import ConvertedStore, apply_to_catalog
from app.gateway import create_gateway_app
from app.media_convert import check_output, ffmpeg_args, find_tool, plan_conversion
from tests.test_gateway import AUTH, DATA, EP, FakeTelegram, TOKEN, gw_settings  # noqa: F401


def probe(vcodec="h264", acodec="aac", pix="yuv420p", profile="High", fmt="flv", channels=2, duration="1440.5"):
    streams = [{"codec_type": "video", "codec_name": vcodec, "pix_fmt": pix, "profile": profile,
                "width": 640, "height": 480}]
    if acodec:
        streams.append({"codec_type": "audio", "codec_name": acodec, "channels": channels})
    return {"format": {"format_name": fmt, "duration": duration}, "streams": streams}


# ---------------------------------------------------------------- what to do with each file
def test_h264_aac_is_only_remuxed():
    p = plan_conversion(probe())
    assert (p.video, p.audio, p.remux_only, p.container) == ("copy", "copy", True, "flv")
    args = ffmpeg_args("ffmpeg", "in", "out", p, probe(), 2)
    assert args[args.index("-c:v") + 1] == "copy" and args[args.index("-c:a") + 1] == "copy"
    assert "+faststart" in args and "libx264" not in args


def test_xvid_and_mp3_are_reencoded():
    pr = probe(vcodec="mpeg4", acodec="mp3", fmt="avi", profile="Advanced Simple Profile")
    p = plan_conversion(pr)
    assert (p.video, p.audio, p.remux_only) == ("h264", "aac", False)
    args = ffmpeg_args("ffmpeg", "in", "out", p, pr, 3)
    assert args[args.index("-c:v") + 1] == "libx264" and args[args.index("-crf") + 1] == "18"
    assert args[args.index("-threads") + 1] == "3" and args[args.index("-c:a") + 1] == "aac"


def test_only_the_incompatible_stream_is_reencoded():
    assert plan_conversion(probe(acodec="mp3")).video == "copy"  # video kept as is
    assert plan_conversion(probe(pix="yuv420p10le", profile="High 10")).video == "h264"  # 10-bit: browsers can't
    assert plan_conversion(probe(acodec=None)).audio == "none"
    surround = probe(acodec="ac3", channels=6)
    assert "-ac" in ffmpeg_args("ffmpeg", "i", "o", plan_conversion(surround), surround, 2)


def test_a_copy_is_checked_before_use():
    ok = probe(fmt="mov,mp4,m4a,3gp,3g2,mj2")
    assert check_output(ok, 1441) is None
    assert "length" in check_output(ok, 1700)
    assert check_output(probe(fmt="matroska"), 1440)
    assert check_output(probe(fmt="mov,mp4", acodec="mp3"), 1440) == "audio isn't AAC"
    with pytest.raises(ValueError):
        plan_conversion({"streams": [{"codec_type": "audio", "codec_name": "aac"}]})


# ---------------------------------------------------------------- catalog and gateway
def _store_with(tmp_path, ep: CatalogEpisode, data: bytes) -> ConvertedStore:
    store = ConvertedStore(tmp_path / "converted")
    store.folder.mkdir(parents=True, exist_ok=True)
    store.path(ep.doc_id).write_bytes(data)
    store.save_entry(ep.doc_id, {"episode_id": ep.id, "size": len(data), "source_size": ep.size,
                                 "source_mime": ep.mime_type, "duration": 1500.0})
    return store


def test_catalog_lists_the_copy_and_keeps_the_episode_id(tmp_path):
    avi = EP(size=5000, mime_type="video/x-msvideo")
    other = EP(id="s1:d8", doc_id=8, size=10, mime_type="video/x-flv")
    cat = Catalog(epoch=0, generated_at=0, shows=[], episodes=[avi, other])
    assert not avi.playable
    store = _store_with(tmp_path, avi, b"x" * 3000)
    assert apply_to_catalog(cat, store) == 1
    new = cat.episodes[0]
    assert (new.id, new.playable, new.size, new.mime_type) == (avi.id, True, 3000, "video/mp4")
    assert (new.source_size, new.source_mime, new.duration_seconds) == (5000, "video/x-msvideo", 1500.0)
    assert apply_to_catalog(cat, store) == 0  # running it again changes nothing
    path = tmp_path / "catalog.json"
    save_catalog_file(cat, path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "source_size" in raw["episodes"][0] and "source_size" not in raw["episodes"][1]
    assert load_catalog_file(path).episodes[0] == new


def test_a_replaced_original_is_not_matched_to_an_old_copy(tmp_path):
    ep = EP(size=5000, mime_type="video/x-msvideo")
    store = _store_with(tmp_path, ep, b"x" * 3000)
    cat = Catalog(epoch=0, generated_at=0, shows=[], episodes=[ep.model_copy(update={"size": 6000})])
    assert apply_to_catalog(cat, store) == 0


def test_gateway_serves_the_copy_from_disk(gw_settings, tmp_path):  # noqa: F811
    original = EP(size=5000, mime_type="video/x-msvideo")
    copy = DATA[:300_000]
    store = _store_with(tmp_path, original, copy)
    telegram = FakeTelegram()
    app = create_gateway_app(gw_settings, streamer=telegram, converted=store,
                             catalog=Catalog(epoch=0, generated_at=0, shows=[], episodes=[]))
    c = TestClient(app)
    served = EP(size=len(copy))
    params = {"id": served.id, "show_id": served.show_id, "message_id": served.message_id,
              "doc_id": served.doc_id, "size": served.size, "start": 1000, "end": 200_999}
    r = c.get("/v1/range", params=params, headers=AUTH)
    assert r.status_code == 200 and r.content == copy[1000:201_000]
    assert telegram.calls == []  # Telegram not involved
    assert c.get("/v1/stats", headers=AUTH).json()["converted_episodes"] == 1
    # the copy deleted: an honest "unavailable", never the original's bytes under the copy's size
    store.path(original.doc_id).unlink()
    assert c.get("/v1/range", params=params, headers=AUTH).status_code == 404
    assert telegram.calls == []


@pytest.mark.skipif(not find_tool("ffmpeg") or not find_tool("ffprobe"), reason="FFmpeg not installed")
def test_real_remux_and_reencode(tmp_path):
    ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")

    def run_probe(path):
        out = subprocess.run([ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                             capture_output=True, check=True)
        return json.loads(out.stdout)

    avi = tmp_path / "in.avi"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=322x240:rate=25:duration=3",
                    "-f", "lavfi", "-i", "sine=duration=3", "-c:v", "mpeg4", "-c:a", "libmp3lame", str(avi)],
                   check=True)
    src = run_probe(avi)
    plan = plan_conversion(src)
    assert (plan.video, plan.audio) == ("h264", "aac")
    out = tmp_path / "out.mp4"
    subprocess.run(ffmpeg_args(ffmpeg, avi, out, plan, src, 1), check=True)
    assert check_output(run_probe(out), plan.duration) is None
    # and the H.264 result, put in another container, is only remuxed
    mkv = tmp_path / "again.mkv"
    shutil.copy(out, tmp_path / "copy.mp4")
    subprocess.run([ffmpeg, "-v", "error", "-i", str(out), "-c", "copy", str(mkv)], check=True)
    again = plan_conversion(run_probe(mkv))
    assert again.remux_only
    out2 = tmp_path / "out2.mp4"
    subprocess.run(ffmpeg_args(ffmpeg, mkv, out2, again, run_probe(mkv), 1), check=True)
    assert check_output(run_probe(out2), again.duration) is None


def test_bulk_reads_are_correct_and_leave_the_viewers_cache_alone(gw_settings):  # noqa: F811
    import asyncio

    from app.gateway_cache import BlockCache, CachingStreamer
    from app.telegram_stream import BLOCK

    data = bytes(range(256)) * (BLOCK * 5 // 256 + 7)

    class Fake(CachingStreamer):
        async def _connected(self):
            return object()

        async def _message(self, ep, *, refresh=False):
            return object()

        async def _fetch_block(self, gw, msg, ep, index):
            await asyncio.sleep(0.001 * (index % 3))  # finish out of order
            return data[index * BLOCK:(index + 1) * BLOCK]

    cache = BlockCache(64 * BLOCK)
    s = Fake(gw_settings, Catalog(epoch=0, generated_at=0, shows=[], episodes=[]), cache)
    ep = EP(size=len(data))

    async def read(start, end, **kw):
        body = await s.open_range(ep, start, end, **kw)
        return b"".join([c async for c in body])

    assert asyncio.run(read(100, len(data) - 1, cache=False)) == data[100:]
    assert cache.size == 0  # nothing kept
    assert asyncio.run(read(BLOCK - 5, 3 * BLOCK + 9, cache=False)) == data[BLOCK - 5:3 * BLOCK + 10]
    assert asyncio.run(read(0, 99)) == data[:100] and cache.size > 0  # a viewer's read is cached as before


# ---------------------------------------------------------------- season / episode numbers
def test_file_names_state_season_and_episode():
    from app.providers.telegram_parsing import parse_file_name as p

    assert p("hahamama.S2E8_480P.mp4") == (2, 8, 8)
    assert p("kadabra.S1E1+2_720P.mp4") == (1, 1, 2)
    assert p("720p נתי מדיה אילת ע1 פ47+48.mp4") == (1, 47, 48)
    assert p("האי ע.2.פ45.avi") == (2, 45, 45)
    assert p("עיר_המלאכים_עונה_2_פרק_26_נשף.mp4") == (2, 26, 26)
    assert p("לולו_סרטים_דאוס_ע1פ17.mp4") == (1, 17, 17)
    assert p("greys-anatomy.S10E7_720P.mp4") == (10, 7, 7)
    for vague in ("BH 25.mp4", "Rec 003.mp4", "אווטר פרק 21.FLV", "2021-10-19_09-08-46.mp4", None):
        assert p(vague) is None  # a bare number isn't trusted


def _ep(n, show="s1", season=1):
    return EP(id=f"{show}:d{n}", show_id=show, doc_id=n, episode=n, season=season)


def test_renumber_uses_names_and_keeps_ids():
    from app.episode_numbers import renumber

    eps = [_ep(1), _ep(2), _ep(3)]
    meta = {"s1:d1": {"file_name": "x.S1E1+2.mp4", "doc_id": 1}, "s1:d2": {"file_name": "x.S1E3.mp4", "doc_id": 2},
            "s1:d3": {"file_name": "x.S2E1.mp4", "doc_id": 3}}
    out, [rep] = renumber(eps, meta)
    assert [(e.id, e.season, e.episode) for e in out] == [("s1:d1", 1, 1), ("s1:d2", 1, 3), ("s1:d3", 2, 1)]
    assert out[0].title == "פרקים 1–2" and rep.applied and rep.seasons_after == 2


def test_renumber_never_guesses():
    from app.episode_numbers import renumber

    eps = [_ep(1), _ep(2)]
    clash = {"s1:d1": {"file_name": "a ע1 פ31.mp4", "doc_id": 1}, "s1:d2": {"file_name": "b ע1 פ31.mp4", "doc_id": 2}}
    out, [rep] = renumber(eps, clash)
    assert out == eps and not rep.applied and rep.collisions == ["S1E31"]
    moved = {"s1:d1": {"file_name": "a.S3E9.mp4", "doc_id": 99}}  # the message now holds another file
    out, [rep] = renumber(eps, moved)
    assert out == eps and not rep.applied
    out, [rep] = renumber(eps, {})
    assert out == eps


def test_a_video_listed_under_two_series_stays_in_the_first():
    from app.episode_numbers import drop_cross_series_duplicates

    a, b = _ep(5, show="s50"), EP(id="s51:d5", show_id="s51", doc_id=5)
    kept, dropped = drop_cross_series_duplicates([b, a], {"s50": 50, "s51": 51})
    assert kept == [a] and dropped == {"s51": 1}
