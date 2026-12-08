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
    telegram.fail = ProviderError("Telegram session is no longer valid (AuthKeyUnregisteredError)")
    r = c.get("/v1/range", params=q(EP(), 0, 9), headers=AUTH)
    assert r.status_code == 503 and "AuthKeyUnregistered" in r.json()["detail"]
    assert "AuthKeyUnregistered" in c.get("/v1/health", headers=AUTH).json()["telegram"]
    telegram.fail = None
    for _ in range(3):  # failures released their slots too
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
