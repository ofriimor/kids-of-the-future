"""Video on demand: sync pipeline, allowlist, admin decisions, access steps, playback links."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.vod.api import build_vod_router
from app.vod.config import ProviderConfig, VodConfig
from app.vod.models import AccessStep, DiscoveredEpisode, DiscoveredShow
from app.vod.providers.base import (
    MediaInfo,
    MediaUnavailable,
    ProviderContext,
    ProviderRateLimited,
    VodProvider,
    VodProviderError,
)
from app.vod.service import VodService
from app.vod.store import VodStore
from app.vod.tokens import TokenSigner
from tests.conftest import FakeClock

DATA = bytes(range(256)) * 300  # 76,800 bytes


def show(ext: str, title: str, n: int, *, interactive: set[int] = frozenset(), expires: dict[int, float] | None = None):
    return DiscoveredShow(external_id=ext, title=title, episodes=[
        DiscoveredEpisode(external_id=f"{ext}/e{i}", season=1 + (i > 2), number=i, title=f"Ep {i}",
                          duration_seconds=60, size=len(DATA), interactive=i in interactive,
                          expires_at=(expires or {}).get(i))
        for i in range(1, n + 1)
    ])


class FakeVod(VodProvider):
    type = "fake"

    def __init__(self, config, ctx, shows=None) -> None:
        super().__init__(config, ctx)
        self.shows = shows if shows is not None else [show("a", "Alpha", 4, interactive={2}), show("b", "Beta", 2)]
        self.fail: Exception | None = None
        self.calls = 0
        self.access_wait = 10.0

    async def discover(self):
        self.calls += 1
        if self.fail:
            raise self.fail
        return self.shows

    async def media_info(self, episode):
        return MediaInfo(size=len(DATA))

    async def open_range(self, episode, start, end):
        if episode.external_id.endswith("gone"):
            raise MediaUnavailable("gone")
        for pos in range(start, end + 1, 1000):
            yield DATA[pos : min(end + 1, pos + 1000)]

    async def access_step(self, episode, challenge_id):
        if not episode.interactive:
            return None
        return AccessStep(url=f"/vod/sponsor/{challenge_id}", title="Sponsor", message="Watch it",
                          min_wait_seconds=self.access_wait)

    async def verify_access(self, episode, challenge):
        return challenge.get("opened_at") is not None and self.ctx_clock() - challenge["opened_at"] >= self.access_wait


@pytest.fixture
def clock():
    return FakeClock(1_900_000_000.0)


@pytest.fixture
def vod(settings, tmp_path, clock):
    settings.admin_token = SecretStr("t" * 32)
    pc = ProviderConfig(id="fake", type="fake", allow=["*"], retries=1, retry_backoff_seconds=0,
                        min_sync_interval_seconds=300)
    prov = FakeVod(pc, ProviderContext(settings=settings, cache_dir=tmp_path / "cache"))
    prov.ctx_clock = clock
    svc = VodService(settings, VodConfig(providers=[pc]), VodStore(tmp_path / "vod.sqlite3"), {"fake": prov}, clock)
    yield svc, prov
    svc.store.close()


@pytest.fixture
def client(vod):
    svc, _ = vod
    asyncio.run(svc.sync.sync(force=True))
    app = FastAPI()
    app.include_router(build_vod_router(svc.settings, lambda request: svc))
    return TestClient(app)


ADMIN = {"X-Admin-Token": "t" * 32}


# ---------------------------------------------------------------- sync
def test_sync_upserts_and_marks_gone(vod, clock):
    svc, prov = vod
    [r] = asyncio.run(svc.sync.sync(force=True))
    assert r.status == "ok" and r.stats["new_shows"] == 2 and r.stats["new_episodes"] == 6
    assert [c.title for c in svc.catalog().shows] == ["Alpha", "Beta"]

    prov.shows = [show("a", "Alpha", 3, interactive={2})]  # Beta and Alpha e4 disappear
    clock.advance(10)
    [r] = asyncio.run(svc.sync.sync(force=True))
    assert r.stats["gone_shows"] == 1 and r.stats["gone_episodes"] == 3
    cards = svc.catalog().shows
    assert [c.title for c in cards] == ["Alpha"] and cards[0].episode_count == 3


def test_allowlist_and_deny(vod):
    svc, prov = vod
    prov.config.allow = ["alph*"]
    asyncio.run(svc.sync.sync(force=True))
    assert [c.title for c in svc.catalog().shows] == ["Alpha"]
    prov.config.allow, prov.config.deny = ["*"], ["b"]
    asyncio.run(svc.sync.sync(force=True))
    assert [c.title for c in svc.catalog().shows] == ["Alpha"]
    prov.config.allow, prov.config.deny = [], []
    asyncio.run(svc.sync.sync(force=True))
    assert svc.catalog().shows == []  # empty allowlist = nothing


def test_min_interval_retries_and_rate_limit(vod, clock):
    svc, prov = vod
    asyncio.run(svc.sync.sync())
    assert asyncio.run(svc.sync.sync())[0].status == "skipped" and prov.calls == 1

    prov.fail = VodProviderError("down")
    [r] = asyncio.run(svc.sync.sync(force=True))
    assert r.status == "error" and prov.calls == 3  # 1 + 1 retry
    assert svc.catalog().shows  # a failed sync keeps the last good catalog

    prov.fail = ProviderRateLimited(120)
    clock.advance(1000)
    assert asyncio.run(svc.sync.sync())[0].status == "rate_limited"
    clock.advance(60)
    assert asyncio.run(svc.sync.sync())[0].status == "skipped"  # still inside the wait


def test_provider_crash_is_contained(vod):
    svc, prov = vod
    prov.fail = RuntimeError("bug")
    assert asyncio.run(svc.sync.sync(force=True))[0].status == "error"
    assert svc.store.provider_status("fake")["last_status"] == "error"


def test_expired_episodes_disappear(vod, clock):
    svc, prov = vod
    prov.shows = [show("a", "Alpha", 2, expires={2: clock.now + 100})]
    asyncio.run(svc.sync.sync(force=True))
    assert svc.catalog().shows[0].episode_count == 2
    clock.advance(101)
    assert svc.catalog().shows[0].episode_count == 1


# ---------------------------------------------------------------- API
def test_catalog_and_show_detail(client):
    cards = client.get("/api/vod/shows").json()["shows"]
    alpha = next(c for c in cards if c["title"] == "Alpha")
    assert alpha["season_count"] == 2 and alpha["episode_count"] == 4
    detail = client.get(f"/api/vod/shows/{alpha['id']}").json()
    assert [s["number"] for s in detail["seasons"]] == [1, 2]
    assert [e["number"] for e in detail["seasons"][0]["episodes"]] == [1, 2]
    assert "ref" not in str(detail) and "external_id" not in str(detail)  # provider internals stay private
    assert client.get("/api/vod/shows/nope").status_code == 404


def _episodes(client, title="Alpha"):
    card = next(c for c in client.get("/api/vod/shows").json()["shows"] if c["title"] == title)
    detail = client.get(f"/api/vod/shows/{card['id']}").json()
    return [e for s in detail["seasons"] for e in s["episodes"]]


def test_play_and_stream_ranges(client):
    ep1 = _episodes(client)[0]
    play = client.post(f"/api/vod/episodes/{ep1['id']}/play").json()
    assert play["status"] == "ok" and play["next_episode_id"] == _episodes(client)[1]["id"]
    r = client.get(play["url"], headers={"Range": "bytes=100-2099"})
    assert r.status_code == 206 and r.content == DATA[100:2100]
    assert r.headers["content-range"] == f"bytes 100-2099/{len(DATA)}"
    assert client.head(play["url"]).headers["content-length"] == str(len(DATA))
    assert client.get(play["url"], headers={"Range": f"bytes={len(DATA)}-"}).status_code == 416
    assert client.get(play["url"][:-3] + "abc").status_code == 403  # tampered signature


def test_access_step_must_be_completed_by_the_viewer(client, clock):
    ep2 = _episodes(client)[1]
    play = client.post(f"/api/vod/episodes/{ep2['id']}/play").json()
    assert play["status"] == "access_required" and play["url"] is None
    cid = play["challenge_id"]
    assert play["access"]["url"] == f"/vod/sponsor/{cid}" and play["access"]["min_wait_seconds"] == 10

    r = client.post(f"/api/vod/access/{cid}/confirm")  # never opened
    assert r.status_code == 409 and r.json()["remaining_seconds"] == 10
    opened = client.post(f"/api/vod/access/{cid}/opened").json()
    assert opened["remaining_seconds"] == 10
    clock.advance(6)
    client.post(f"/api/vod/access/{cid}/opened")  # reloading doesn't restart the timer
    r = client.post(f"/api/vod/access/{cid}/confirm")
    assert r.status_code == 409 and r.json()["remaining_seconds"] == pytest.approx(4)
    clock.advance(4)
    ok = client.post(f"/api/vod/access/{cid}/confirm").json()
    assert ok["status"] == "ok" and ok["url"]
    assert client.post(f"/api/vod/access/{cid}/confirm").status_code == 404  # single use


def test_links_expire_and_can_be_revoked(client, vod, clock):
    svc, _ = vod
    url = client.post(f"/api/vod/episodes/{_episodes(client)[0]['id']}/play").json()["url"]
    assert client.head(url).status_code == 200
    assert client.post("/api/admin/vod/revoke-links", headers=ADMIN).json()["ok"]
    assert client.head(url).status_code == 403
    url = client.post(f"/api/vod/episodes/{_episodes(client)[0]['id']}/play").json()["url"]
    clock.advance(svc.settings.vod_link_ttl_minutes * 60 + 1)
    assert client.head(url).status_code == 403


def test_admin_requires_token_and_is_audited(client):
    assert client.get("/api/admin/vod").status_code == 401
    assert client.get("/api/admin/vod", headers={"X-Admin-Token": "wrong"}).status_code == 401
    over = client.get("/api/admin/vod", headers=ADMIN).json()
    assert over["enabled"] and over["providers"][0]["status"]["last_status"] == "ok"
    alpha = next(s for s in over["shows"] if s["title"] == "Alpha")

    assert client.post(f"/api/admin/vod/show/{alpha['id']}/status", json={"status": "removed"},
                       headers=ADMIN).json()["ok"]
    assert [c["title"] for c in client.get("/api/vod/shows").json()["shows"]] == ["Beta"]
    assert client.get(f"/api/vod/shows/{alpha['id']}").status_code == 404
    log = client.get("/api/admin/vod", headers=ADMIN).json()["audit"]
    assert log[0]["action"] == "show.removed" and log[0]["target"] == alpha["id"]


def test_admin_removal_survives_sync(client, vod):
    svc, _ = vod
    alpha = next(s for s in client.get("/api/admin/vod", headers=ADMIN).json()["shows"] if s["title"] == "Alpha")
    ep = alpha["episodes"][0]
    client.post(f"/api/admin/vod/episode/{ep['id']}/status", json={"status": "hidden"}, headers=ADMIN)
    client.post("/api/admin/vod/sync", json={}, headers=ADMIN)
    assert ep["id"] not in [e["id"] for e in _episodes(client)]
    client.post(f"/api/admin/vod/episode/{ep['id']}/status", json={"status": "active"}, headers=ADMIN)
    assert ep["id"] in [e["id"] for e in _episodes(client)]


def test_kill_switch_turns_everything_off(client):
    url = client.post(f"/api/vod/episodes/{_episodes(client)[0]['id']}/play").json()["url"]
    client.post("/api/admin/vod/kill-switch", json={"on": True}, headers=ADMIN)
    assert client.get("/api/vod/status").json() == {"enabled": False, "reason": "switched_off"}
    assert client.get("/api/vod/shows").status_code == 404
    assert client.head(url).status_code == 404
    client.post("/api/admin/vod/kill-switch", json={"on": False}, headers=ADMIN)
    assert client.get("/api/vod/status").json()["enabled"] is True


def test_admin_disabled_without_token(client, vod):
    svc, _ = vod
    svc.settings.admin_token = SecretStr("")
    assert client.get("/api/admin/vod", headers=ADMIN).status_code == 403


def test_vod_off_when_not_configured(settings):
    app = FastAPI()
    app.include_router(build_vod_router(settings, lambda request: None))
    c = TestClient(app)
    assert c.get("/api/vod/status").json() == {"enabled": False, "reason": "not_configured"}
    assert c.get("/api/vod/shows").status_code == 404


# ---------------------------------------------------------------- tokens
def test_token_signer():
    s = TokenSigner(b"k" * 32)
    tok = s.sign("x.y.z", 2000, 3)
    assert s.verify(tok, 1999, 3) == "x.y.z"
    assert s.verify(tok, 2000, 3) is None  # expired
    assert s.verify(tok, 1000, 4) is None  # revoked epoch
    assert TokenSigner(b"o" * 32).verify(tok, 1000, 3) is None
    assert s.verify("garbage", 0, 3) is None and s.verify("a.b", 0, 3) is None


# ---------------------------------------------------------------- serverless (stateless) mode
def _instance(settings, tmp_path, clock, name):
    """One serverless instance: its own temp database, the same environment."""
    pc = ProviderConfig(id="fake", type="fake", allow=["*"], retries=1, retry_backoff_seconds=0)
    prov = FakeVod(pc, ProviderContext(settings=settings, cache_dir=tmp_path / name))
    prov.ctx_clock = clock
    svc = VodService(settings, VodConfig(providers=[pc]), VodStore(tmp_path / f"{name}.sqlite3"), {"fake": prov}, clock)
    app = FastAPI()
    app.include_router(build_vod_router(settings, lambda request: svc))
    return svc, prov, TestClient(app)


def test_serverless_instances_share_nothing_but_agree(settings, tmp_path, clock):
    settings = settings.model_copy(update={"serverless": True, "admin_token": SecretStr("t" * 32),
                                           "telegram_session_string": SecretStr("s" * 40)})
    a, prov_a, ca = _instance(settings, tmp_path, clock, "a")
    b, _, cb = _instance(settings, tmp_path, clock, "b")

    # Each instance syncs on its first request; ids are the same everywhere.
    assert prov_a.calls == 0
    shows_a = ca.get("/api/vod/shows").json()["shows"]
    assert prov_a.calls == 1 and [s["id"] for s in shows_a] == [s["id"] for s in cb.get("/api/vod/shows").json()["shows"]]
    ca.get("/api/vod/shows")
    assert prov_a.calls == 1  # not again until the sync interval passes

    # A link made by instance A plays on instance B.
    eps = ca.get(f"/api/vod/shows/{shows_a[0]['id']}").json()["seasons"][0]["episodes"]
    url = ca.post(f"/api/vod/episodes/{eps[0]['id']}/play").json()["url"]
    assert cb.get(url, headers={"Range": "bytes=0-9"}).status_code == 206

    # Access step across instances: play on A, sponsor page on B, confirm on A.
    cid = ca.post(f"/api/vod/episodes/{eps[1]['id']}/play").json()["challenge_id"]
    assert ca.post(f"/api/vod/access/{cid}/confirm", json={"proof": None}).status_code == 409
    opened = cb.post(f"/api/vod/access/{cid}/opened", json={}).json()
    proof = opened["proof"]
    clock.advance(6)
    again = cb.post(f"/api/vod/access/{cid}/opened", json={"proof": proof}).json()  # reload keeps the timer
    assert again["remaining_seconds"] == pytest.approx(4)
    r = ca.post(f"/api/vod/access/{cid}/confirm", json={"proof": proof})
    assert r.status_code == 409 and r.json()["remaining_seconds"] == pytest.approx(4)
    clock.advance(4)
    assert ca.post(f"/api/vod/access/{cid}/confirm", json={"proof": proof}).json()["status"] == "ok"

    # Forged values are refused.
    other = ca.post(f"/api/vod/episodes/{eps[1]['id']}/play").json()["challenge_id"]
    clock.advance(1)
    assert ca.post(f"/api/vod/access/{other}/confirm", json={"proof": proof}).status_code == 409  # proof of another step
    assert ca.post("/api/vod/access/abc.def/confirm", json={}).status_code == 404
    clock.advance(3601)
    assert ca.post(f"/api/vod/access/{cid}/confirm", json={"proof": proof}).status_code == 404  # expired

    # Admin is read-only.
    assert ca.get("/api/admin/vod", headers=ADMIN).json()["read_only"] is True
    assert ca.post("/api/admin/vod/kill-switch", json={"on": True}, headers=ADMIN).status_code == 409
    assert ca.post("/api/admin/vod/revoke-links", headers=ADMIN).status_code == 409
    a.store.close()
    b.store.close()


def test_sealed_values():
    s = TokenSigner(b"k" * 32)
    v = s.seal("c", "show.ep", 123.9)
    assert s.unseal(v, "c", 2) == ["show.ep", "123"]
    assert s.unseal(v, "o", 2) is None
    assert TokenSigner(b"x" * 32).unseal(v, "c", 2) is None
    assert s.unseal("garbage", "c", 2) is None
