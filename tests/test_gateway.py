"""The Telegram gateway: Vercel never connects to Telegram itself (AuthKeyDuplicatedError)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.catalog import Catalog, CatalogEpisode
from app.gateway import AlreadyRunning, create_gateway_app, exclusive_lock
from app.models import Show
from app.providers.base import EpisodeUnavailable, ProviderError
from app.providers.telegram_provider import TelethonGateway
from app.telegram_remote import RemoteStreamer

TOKEN = "g" * 40
DATA = bytes(range(256)) * 4000  # 1,024,000 bytes
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class _Client:
    async def get_me(self):
        return object()


class _Gw:
    client = _Client()

    async def _guard(self, awaitable):
        return await awaitable


class FakeTelegram:
    """Stands in for TelegramStreamer inside the gateway."""

    def __init__(self):
        self.calls = []
        self.fail: Exception | None = None

    async def _connected(self):
        if self.fail:
            raise self.fail
        return _Gw()

    async def open_range(self, ep, start, end):
        self.calls.append((ep.id, ep.message_id, ep.doc_id, start, end))
        if self.fail:
            raise self.fail

        async def gen():
            for pos in range(start, end + 1, 100_000):
                yield DATA[pos:min(end + 1, pos + 100_000)]
        return gen()


def EP(**kw):
    base = dict(id="s1:d7", show_id="s1", season=1, episode=1, duration_seconds=60, message_id=5, doc_id=7,
                size=len(DATA), mime_type="video/mp4")
    base.update(kw)
    return CatalogEpisode(**base)


@pytest.fixture
def gw_settings(settings):
    settings.telegram_gateway_token = SecretStr(TOKEN)
    settings.gateway_max_concurrent = 2
    return settings


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def gateway(gw_settings, telegram):
    return create_gateway_app(gw_settings, streamer=telegram, catalog=Catalog(epoch=0, generated_at=0, shows=[],
                                                                              episodes=[]))


def q(ep, start, end):
    return {"id": ep.id, "show_id": ep.show_id, "message_id": ep.message_id, "doc_id": ep.doc_id, "size": ep.size,
            "start": start, "end": end}


# ---------------------------------------------------------------- the gateway
def test_gateway_needs_the_secret(gateway):
    c = TestClient(gateway)
    assert c.get("/health").json() == {"status": "ok"}  # liveness only, no details
    assert c.get("/v1/health").status_code == 401
    assert c.get("/v1/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/v1/range", params=q(EP(), 0, 9)).status_code == 401
    assert c.get("/v1/health", headers=AUTH).json()["telegram"] == "ok"


def test_gateway_refuses_a_weak_secret(settings):
    settings.telegram_gateway_token = SecretStr("short")
    with pytest.raises(SystemExit):
        create_gateway_app(settings, streamer=FakeTelegram())


def test_gateway_streams_ranges_and_frees_slots(gateway, telegram):
    c = TestClient(gateway)
    for _ in range(5):  # more than gateway_max_concurrent: slots are released after each response
        r = c.get("/v1/range", params=q(EP(), 1000, 250_999), headers=AUTH)
        assert r.status_code == 200 and r.content == DATA[1000:251_000]
        assert r.headers["content-length"] == "250000"
    assert telegram.calls[0] == ("s1:d7", 5, 7, 1000, 250_999)
    assert c.get("/v1/range", params=q(EP(), 10, 5), headers=AUTH).status_code == 416
    assert c.get("/v1/range", params=q(EP(), 0, len(DATA)), headers=AUTH).status_code == 416


def test_gateway_errors(gateway, telegram):
    c = TestClient(gateway)
    telegram.fail = EpisodeUnavailable("gone")
    assert c.get("/v1/range", params=q(EP(), 0, 9), headers=AUTH).status_code == 404
    telegram.fail = ProviderError("Telegram connection problem: OSError")  # temporary
    r = c.get("/v1/range", params=q(EP(), 0, 9), headers=AUTH)
    assert r.status_code == 503 and "connection problem" in r.json()["detail"]
    assert "connection problem" in c.get("/v1/health", headers=AUTH).json()["telegram"]
    telegram.fail = None
    for _ in range(3):  # recovers, and failures released their slots too
        assert c.get("/v1/range", params=q(EP(), 0, 9), headers=AUTH).status_code == 200


def test_only_one_gateway_per_login(tmp_path):
    lock = tmp_path / "rktv.gateway.lock"
    with exclusive_lock(lock):
        with pytest.raises(AlreadyRunning):
            with exclusive_lock(lock):
                pass
    with exclusive_lock(lock):  # released when the first one stops
        pass


# ---------------------------------------------------------------- the website's side
def remote(gw_settings, gateway, url="https://gateway.test"):
    gw_settings.telegram_gateway_url = url
    return RemoteStreamer(gw_settings, transport=httpx.ASGITransport(app=gateway))


async def collect(body):
    return b"".join([c async for c in body])


@pytest.mark.anyio
async def test_remote_streamer_through_the_gateway(gw_settings, gateway, telegram):
    rs = remote(gw_settings, gateway)
    assert rs.configured
    assert await collect(await rs.open_range(EP(), 500, 300_499)) == DATA[500:300_500]
    assert await rs.check() == "ok"
    telegram.fail = EpisodeUnavailable("gone")
    with pytest.raises(EpisodeUnavailable):
        await rs.open_range(EP(), 0, 9)
    telegram.fail = ProviderError("down")
    with pytest.raises(ProviderError):
        await rs.open_range(EP(), 0, 9)


@pytest.mark.anyio
async def test_remote_streamer_failures(gw_settings, gateway):
    gw_settings.telegram_gateway_token = SecretStr("x" * 40)  # not the gateway's secret
    rs = remote(gw_settings, gateway)
    with pytest.raises(ProviderError, match="401"):
        await rs.open_range(EP(), 0, 9)
    assert "401" in await rs.check()

    gw_settings.telegram_gateway_url = ""
    unconfigured = RemoteStreamer(gw_settings)
    assert not unconfigured.configured
    with pytest.raises(ProviderError):
        await unconfigured.open_range(EP(), 0, 9)

    def refuse(request):
        raise httpx.ConnectError("refused")

    gw_settings.telegram_gateway_url = "https://down.test"
    gw_settings.telegram_gateway_token = SecretStr(TOKEN)
    down = RemoteStreamer(gw_settings, transport=httpx.MockTransport(refuse))
    with pytest.raises(ProviderError, match="not reachable"):
        await down.open_range(EP(), 0, 9)


def test_serverless_never_connects_to_telegram_directly(settings, monkeypatch):
    import app.telegram_stream as ts

    monkeypatch.setattr(ts, "_SHARED", None)
    settings.serverless = True
    settings.telegram_session_string = SecretStr("would-be-a-login")
    streamer = ts.shared_streamer(settings, Catalog(epoch=0, generated_at=0, shows=[], episodes=[]))
    assert isinstance(streamer, RemoteStreamer) and not streamer.configured
    with pytest.raises(ProviderError, match="serverless"):
        asyncio.run(TelethonGateway(settings).start())


def test_serverless_site_plays_through_the_gateway(gw_settings, gateway, telegram):
    """The real serverless app, its media route, the gateway, and (fake) Telegram."""
    from app.serverless import create_serverless_app

    gw_settings.serverless = True
    ep = EP()
    catalog = Catalog(epoch=0, generated_at=0, shows=[Show(id="s1", title="אחת")], episodes=[ep])
    site = create_serverless_app(gw_settings, catalog=catalog, streamer=remote(gw_settings, gateway))
    c = TestClient(site)
    r = c.get(f"/api/media/{ep.media_id}", headers={"Range": "bytes=100-199999"})
    assert r.status_code == 206 and r.content == DATA[100:200_000]
    assert c.get("/health?telegram=1").json()["telegram"] == "ok"
    telegram.fail = ProviderError("down")
    r = c.get(f"/api/media/{ep.media_id}", headers={"Range": "bytes=0-9"})
    assert r.status_code == 503 and r.headers["retry-after"] == "3"


def test_gateway_slows_down_guessing(gateway):
    c = TestClient(gateway)
    codes = [c.get("/v1/health", headers={"Authorization": f"Bearer guess{i}"}).status_code for i in range(25)]
    assert codes[:20] == [401] * 20 and set(codes[20:]) == {429}
    assert c.get("/health").status_code == 200  # liveness stays open
    assert c.get("/v1/health", headers=AUTH).status_code == 200  # the real secret still works


# ---------------------------------------------------------------- direct video links (browser -> gateway)
from app.gateway_cache import BlockCache  # noqa: E402
from app.media_links import direct_url, media_key, sign, verify  # noqa: E402


def test_signed_links(gw_settings):
    key = media_key(TOKEN)
    tok = sign(key, EP(), 2000)
    claim = verify(key, tok, 1000)
    assert (claim.episode_id, claim.message_id, claim.doc_id, claim.size) == ("s1:d7", 5, 7, len(DATA))
    assert verify(key, tok, 2000) is None  # expired
    assert verify(media_key("h" * 40), tok, 1000) is None  # another secret
    p64, s64 = tok.split(".")
    import base64
    payload = base64.urlsafe_b64decode(p64 + "=" * (-len(p64) % 4)).replace(b"|7|", b"|8|")  # another file
    assert verify(key, base64.urlsafe_b64encode(payload).rstrip(b"=").decode() + "." + s64, 1000) is None
    assert verify(key, "garbage", 1000) is None and verify(key, "a.b.c", 1000) is None
    assert TOKEN not in tok  # the gateway secret never appears in a link

    gw_settings.telegram_gateway_url = "https://gw.example"
    assert direct_url(gw_settings, EP(), 2000).startswith("https://gw.example/m/")
    gw_settings.gateway_direct_media = False
    assert direct_url(gw_settings, EP(), 2000) is None


def test_browser_fetches_video_from_the_gateway(gateway, telegram):
    import time

    c = TestClient(gateway)
    link = "/m/" + sign(media_key(TOKEN), EP(), time.time() + 600)
    r = c.get(link, headers={"Range": "bytes=1000-"})  # what a <video> element sends
    assert r.status_code == 206 and r.headers["content-type"] == "video/mp4"
    assert r.headers["content-range"] == f"bytes 1000-{len(DATA) - 1}/{len(DATA)}"
    assert r.content == DATA[1000:] and r.headers["content-length"] == str(len(DATA) - 1000)
    assert r.headers["accept-ranges"] == "bytes" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["access-control-allow-origin"] == "https://kids-of-the-future-gold.vercel.app"
    seek = c.get(link, headers={"Range": "bytes=500000-500099"})
    assert seek.status_code == 206 and seek.content == DATA[500000:500100]
    head = c.head(link)
    assert head.status_code == 200 and head.headers["content-length"] == str(len(DATA))
    assert c.get(link, headers={"Range": f"bytes={len(DATA)}-"}).status_code == 416
    assert c.options(link).headers["access-control-allow-headers"] == "range"

    expired = "/m/" + sign(media_key(TOKEN), EP(), time.time() - 1)
    assert c.get(expired, headers={"Range": "bytes=0-9"}).status_code == 403
    assert c.get("/m/" + link[3:-2] + "xx").status_code == 403  # tampered
    assert c.get("/m/..%2F..%2F.env").status_code in (403, 404)  # never a file
    stats = c.get("/v1/stats", headers=AUTH).json()
    assert stats["forged_links"] == 2 and stats["requests"] == 2 and stats["gb_this_month"] >= 0


def test_responses_are_capped_for_short_connections(gw_settings, telegram):
    import time

    gw_settings.gateway_response_mb = 1
    app = create_gateway_app(gw_settings, streamer=telegram, catalog=Catalog(epoch=0, generated_at=0, shows=[],
                                                                             episodes=[]))
    big = EP(size=len(DATA) * 3)
    telegram_data = DATA * 3

    async def open_range(ep, start, end):
        async def gen():
            yield telegram_data[start:end + 1]
        return gen()
    telegram.open_range = open_range
    r = TestClient(app).get("/m/" + sign(media_key(TOKEN), big, time.time() + 60), headers={"Range": "bytes=0-"})
    assert r.status_code == 206 and len(r.content) == 1024 * 1024
    assert r.headers["content-range"] == f"bytes 0-{1024 * 1024 - 1}/{big.size}"


@pytest.mark.anyio
async def test_block_cache_shares_and_dedupes():
    cache = BlockCache(3 * 10)
    calls = []

    def loader(n):
        async def load():
            calls.append(n)
            await asyncio.sleep(0.01)
            return bytes([n]) * 10
        return load

    a, b = await asyncio.gather(cache.get(("d", 1), loader(1)), cache.get(("d", 1), loader(1)))
    assert a == b == b"\x01" * 10 and calls == [1]  # two viewers, one download
    assert await cache.get(("d", 1), loader(1)) == a and calls == [1]  # cached
    for n in (2, 3, 4):
        await cache.get(("d", n), loader(n))
    assert cache.size <= 30 and ("d", 1) not in cache._blocks  # least recently used dropped

    async def boom():
        raise ProviderError("down")
    with pytest.raises(ProviderError):
        await cache.get(("d", 9), boom)
    assert ("d", 9) not in cache._blocks and not cache._inflight  # failures are not cached


def test_site_sends_browsers_to_the_gateway(gw_settings, gateway):
    """Live channel and library hand out signed gateway links; the page's CSP allows them."""
    from app.serverless import create_serverless_app

    gw_settings.serverless = True
    import time

    ep = EP()
    catalog = Catalog(epoch=time.time() - 10, generated_at=0, shows=[Show(id="s1", title="אחת")], episodes=[ep])
    streamer = remote(gw_settings, gateway)
    gw_settings.telegram_gateway_url = "https://gw.example"
    site = TestClient(create_serverless_app(gw_settings, catalog=catalog, streamer=streamer))
    live = site.get("/api/channel/live").json()
    url = live["now"]["media"]["url"]
    assert url.startswith("https://gw.example/m/") and TOKEN not in url
    assert live["now"]["media"]["fallback_url"] == f"/api/media/{ep.media_id}"  # for browsers that refuse the gateway
    assert verify(media_key(TOKEN), url.rsplit("/", 1)[1], 0).doc_id == 7
    csp = site.get("/").headers["content-security-policy"]
    assert "media-src 'self' https://gw.example;" in csp and "connect-src 'self';" in csp
    page = site.get("/").text + site.get("/static/vod.js").text + site.get("/static/player.js").text
    assert TOKEN not in page and "gw.example" not in page


def test_public_status_shows_no_details(gw_settings, gateway, telegram):
    import time

    from app.serverless import create_serverless_app

    gw_settings.serverless = True
    catalog = Catalog(epoch=time.time() - 10, generated_at=0, shows=[Show(id="s1", title="אחת")], episodes=[EP()])
    site = TestClient(create_serverless_app(gw_settings, catalog=catalog, streamer=remote(gw_settings, gateway)))
    body = site.get("/api/status").json()
    assert body == {"site": True, "gateway": True, "telegram": True, "episodes": 1}
    assert site.get("/status").status_code == 200 and "status.js" in site.get("/status").text


def test_revoked_login_stops_all_attempts(gateway, telegram):
    import time

    c = TestClient(gateway)
    telegram.fail = ProviderError("Telegram session is no longer valid (AuthKeyDuplicatedError). Run: ...")
    link = "/m/" + sign(media_key(TOKEN), EP(), time.time() + 60)
    assert c.get(link, headers={"Range": "bytes=0-9"}).status_code == 503
    calls = len(telegram.calls)
    telegram.fail = None  # even if it would work now: no new attempts with a revoked login
    for _ in range(3):
        assert c.get(link, headers={"Range": "bytes=0-9"}).status_code == 503
    assert len(telegram.calls) == calls
    assert "no longer valid" in c.get("/v1/health", headers=AUTH).json()["telegram"]
    assert c.get("/v1/stats", headers=AUTH).json()["login_revoked"] is True


@pytest.mark.anyio
async def test_short_telegram_rate_limits_are_waited_out(settings):
    """Telegram's "wait 1 s" pauses all downloads briefly instead of breaking a viewer's video."""
    from telethon import errors

    from app.gateway_cache import CachingStreamer

    class _Iter:
        def __init__(self, outer, offset):
            self.outer, self.offset = outer, offset

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.outer.calls += 1
            if self.outer.flood:
                self.outer.flood -= 1
                raise errors.FloodWaitError(request=None, capture=0)
            return DATA[self.offset:self.offset + 512 * 1024]

        async def close(self):
            pass

    class _TgClient:
        calls, flood = 0, 2

        def iter_download(self, doc, offset, **kw):
            return _Iter(self, offset)

    class _GwLike:
        client = _TgClient()

    streamer = CachingStreamer(settings, Catalog(epoch=0, generated_at=0, shows=[], episodes=[]), BlockCache(0))
    data = await streamer._download_block(_GwLike(), type("M", (), {"document": object()})(), EP(), 1)
    assert data == DATA[512 * 1024:1024 * 1024] and streamer.flood_waits == 2 and _GwLike.client.calls == 3

    _GwLike.client.flood = 99  # Telegram keeps saying wait: give up with a clear error
    with pytest.raises(ProviderError, match="rate limit"):
        await streamer._download_block(_GwLike(), type("M", (), {"document": object()})(), EP(), 2)


def test_site_publishes_no_api_docs(gw_settings):
    from app.serverless import create_serverless_app

    gw_settings.serverless = True
    site = TestClient(create_serverless_app(gw_settings, catalog=Catalog(epoch=0, generated_at=0, shows=[],
                                                                         episodes=[])))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert site.get(path).status_code == 404
