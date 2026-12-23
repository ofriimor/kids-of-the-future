"""Asynchronous episode retrieval: preparing jobs, the site's own sponsor screen, timeouts and errors."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.vod.api import build_vod_router
from app.vod.config import ProviderConfig, SponsorConfig, VodConfig
from app.vod.models import StoredEpisode
from app.vod.providers import build_vod_provider
from app.vod.providers.base import ProviderContext, Retrieval, VodProviderError
from app.vod.service import VodService
from app.vod.store import VodStore
from tests.test_vod import DATA, FakeVod, show


class SlowVod(FakeVod):
    """A source whose episodes take ``prepare`` seconds to become available."""

    type = "slow"

    def __init__(self, config, ctx, shows=None) -> None:
        super().__init__(config, ctx, shows)
        self.prepare = 8.0
        self.outcome = "ready"  # what the job ends with: "ready" | "failed" | "error"
        self.started = 0

    async def start_retrieval(self, episode):
        self.started += 1
        return Retrieval("pending", ticket=f"job-{episode.number}", retry_after=3, progress=0.0, message="Preparing")

    async def check_retrieval(self, episode, ticket, started_at):
        assert ticket == f"job-{episode.number}"
        elapsed = self.ctx_clock() - started_at
        if elapsed < self.prepare:
            return Retrieval("pending", ticket=ticket, retry_after=3, progress=elapsed / self.prepare)
        if self.outcome == "failed":
            return Retrieval("failed", message="Source said no", retryable=False)
        if self.outcome == "error":
            raise VodProviderError("source unreachable")
        return Retrieval("ready")


def build(settings, tmp_path, clock, *, sponsor: SponsorConfig | None = None, name: str = "a", timeout: float = 60):
    pc = ProviderConfig(id="slow", type="slow", allow=["*"], retries=1, retry_backoff_seconds=0)
    prov = SlowVod(pc, ProviderContext(settings=settings, cache_dir=tmp_path / name),
                   [show("a", "Alpha", 3, interactive={2})])
    prov.ctx_clock = clock
    cfg = VodConfig(providers=[pc], sponsor=sponsor or SponsorConfig(), retrieval_timeout_seconds=timeout)
    svc = VodService(settings, cfg, VodStore(tmp_path / f"{name}.sqlite3"), {"slow": prov}, clock)
    asyncio.run(svc.sync.sync(force=True))
    app = FastAPI()
    app.include_router(build_vod_router(settings, lambda request: svc))
    return svc, prov, TestClient(app)


def episodes(client):
    card = client.get("/api/vod/shows").json()["shows"][0]
    return [e for s in client.get(f"/api/vod/shows/{card['id']}").json()["seasons"] for e in s["episodes"]]


@pytest.fixture
def clock():
    from tests.conftest import FakeClock
    return FakeClock(1_900_000_000.0)


def test_episode_is_prepared_then_plays(settings, tmp_path, clock):
    svc, prov, client = build(settings, tmp_path, clock)
    ep = episodes(client)[0]
    first = client.post(f"/api/vod/episodes/{ep['id']}/play").json()
    assert first["status"] == "preparing" and first["url"] is None
    prep = first["preparing"]
    assert prep["poll_after_seconds"] == 3 and prep["sponsor"] is None and not prep["ready"]
    assert prep["timeout_at"] - prep["started_at"] == 60 and prep["server_time"] == clock()

    clock.advance(4)
    poll = client.get(f"/api/vod/jobs/{prep['job_id']}").json()
    assert poll["status"] == "preparing" and poll["preparing"]["progress"] == pytest.approx(0.5)
    assert prov.started == 1  # polling checks the job, it doesn't start a new one

    clock.advance(4)
    done = client.get(f"/api/vod/jobs/{prep['job_id']}").json()
    assert done["status"] == "ok" and done["url"]
    r = client.get(done["url"], headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and r.content == DATA[:100]


def test_own_sponsor_screen_has_a_minimum_time(settings, tmp_path, clock):
    sponsor = SponsorConfig(enabled=True, title="Our sponsor", text="Hello", image_url="/static/ad.png",
                            link_url="https://example.com/ad", min_seconds=12)
    svc, prov, client = build(settings, tmp_path, clock, sponsor=sponsor)
    prov.prepare = 2
    job = client.post(f"/api/vod/episodes/{episodes(client)[0]['id']}/play").json()["preparing"]
    assert job["sponsor"] == {"title": "Our sponsor", "text": "Hello", "image_url": "/static/ad.png",
                              "link_url": "https://example.com/ad", "link_label": "למידע נוסף"}
    clock.advance(3)  # the episode is ready, the sponsor's time isn't over
    poll = client.get(f"/api/vod/jobs/{job['job_id']}").json()
    assert poll["status"] == "preparing" and poll["preparing"]["ready"]
    assert poll["preparing"]["show_until"] == job["started_at"] + 12
    assert poll["preparing"]["poll_after_seconds"] == 2  # min(retry_after, time left)
    clock.advance(9)
    assert client.get(f"/api/vod/jobs/{job['job_id']}").json()["status"] == "ok"


def test_sponsor_urls_must_be_safe(settings, tmp_path, clock):
    sponsor = SponsorConfig(enabled=True, image_url="javascript:alert(1)", link_url="http://plain.example")
    _, _, client = build(settings, tmp_path, clock, sponsor=sponsor)
    sp = client.post(f"/api/vod/episodes/{episodes(client)[0]['id']}/play").json()["preparing"]["sponsor"]
    assert sp["image_url"] is None and sp["link_url"] is None


def test_sponsor_alone_is_shown_for_instant_sources(settings, tmp_path, clock):
    """A source with no preparation: the sponsor screen still runs its minimum time."""
    pc = ProviderConfig(id="fast", type="fake", allow=["*"])
    prov = FakeVod(pc, ProviderContext(settings=settings, cache_dir=tmp_path / "c"), [show("a", "Alpha", 1)])
    prov.ctx_clock = clock
    svc = VodService(settings, VodConfig(providers=[pc], sponsor=SponsorConfig(enabled=True, min_seconds=5)),
                     VodStore(tmp_path / "f.sqlite3"), {"fast": prov}, clock)
    asyncio.run(svc.sync.sync(force=True))
    ep = svc.store.episodes()[0]
    first = asyncio.run(svc.play(ep.id))
    assert first.status == "preparing" and first.preparing.ready
    clock.advance(5)
    assert asyncio.run(svc.job(first.preparing.job_id)).status == "ok"


def test_failure_timeout_and_unreachable_source(settings, tmp_path, clock):
    svc, prov, client = build(settings, tmp_path, clock, timeout=30)
    ep = episodes(client)[0]

    def job():
        return client.post(f"/api/vod/episodes/{ep['id']}/play").json()["preparing"]["job_id"]

    prov.outcome = "failed"
    jid = job()
    clock.advance(10)
    r = client.get(f"/api/vod/jobs/{jid}")
    assert r.status_code == 502 and r.json() == {"error": "retrieval_failed", "detail": "Source said no",
                                                 "retryable": False}

    prov.outcome = "error"
    jid = job()
    clock.advance(10)
    r = client.get(f"/api/vod/jobs/{jid}")
    assert r.status_code == 503 and r.json()["retryable"] and r.headers["retry-after"] == "3"

    prov.outcome, prov.prepare = "ready", 1000
    jid = job()
    clock.advance(31)
    r = client.get(f"/api/vod/jobs/{jid}")
    assert r.status_code == 504 and r.json()["error"] == "retrieval_timeout"


def test_jobs_cannot_be_forged_or_kept(settings, tmp_path, clock):
    svc, prov, client = build(settings, tmp_path, clock, timeout=1800)
    ep = episodes(client)[0]
    jid = client.post(f"/api/vod/episodes/{ep['id']}/play").json()["preparing"]["job_id"]
    assert client.get(f"/api/vod/jobs/{jid[:-4]}abcd").status_code == 404
    forged = svc.signer.seal("c", ep["id"], clock())  # a challenge id isn't a job id
    assert client.get(f"/api/vod/jobs/{forged}").status_code == 404
    clock.advance(3601)
    assert client.get(f"/api/vod/jobs/{jid}").status_code == 404


def test_access_step_comes_first_then_preparation(settings, tmp_path, clock):
    svc, prov, client = build(settings, tmp_path, clock)
    ep2 = episodes(client)[1]
    play = client.post(f"/api/vod/episodes/{ep2['id']}/play").json()
    assert play["status"] == "access_required" and prov.started == 0  # nothing fetched before the viewer's step
    cid = play["challenge_id"]
    client.post(f"/api/vod/access/{cid}/opened")
    clock.advance(10)
    ok = client.post(f"/api/vod/access/{cid}/confirm").json()
    assert ok["status"] == "preparing" and prov.started == 1


def test_any_instance_can_answer_a_poll(settings, tmp_path, clock):
    """Serverless: the job id is a signed value, so another instance can continue it."""
    settings.vod_secret = SecretStr("s" * 32)
    _, _, a = build(settings, tmp_path, clock, name="a")
    _, _, b = build(settings, tmp_path, clock, name="b")
    jid = a.post(f"/api/vod/episodes/{episodes(a)[0]['id']}/play").json()["preparing"]["job_id"]
    clock.advance(8)
    assert b.get(f"/api/vod/jobs/{jid}").json()["status"] == "ok"


@pytest.mark.anyio
async def test_mock_prepares_in_the_background(settings, tmp_path):
    prov = build_vod_provider(ProviderConfig(id="m", type="mock", options={
        "shows": [{"id": "one", "title": "One", "seasons": 1, "episodes_per_season": 2}],
        "min_seconds": 5, "max_seconds": 5, "interactive_every": 0,
        "retrieval_seconds": 3, "retrieval_fail_every": 2}),
        ProviderContext(settings=settings, cache_dir=tmp_path / "cache"))
    assert prov.capabilities.async_retrieval
    shows = await prov.discover()
    d1, d2 = shows[0].episodes

    def stored(d):
        return StoredEpisode(id="x", show_id="s", provider_id="m", external_id=d.external_id, season=d.season,
                             number=d.number, title=d.title, description="", duration_seconds=d.duration_seconds,
                             size=0, mime_type="video/mp4", interactive=False, expires_at=None, ref=d.ref,
                             status="active", available=True, first_seen=0, last_seen=0)

    e1, e2 = stored(d1), stored(d2)
    start = await prov.start_retrieval(e1)
    assert start.state == "pending"
    now = time.time()
    assert (await prov.check_retrieval(e1, start.ticket, now)).state == "pending"  # too early
    await prov._jobs[e1.external_id]  # the background render finishes
    assert (await prov.check_retrieval(e1, start.ticket, now - 3)).state == "ready"

    fail = await prov.start_retrieval(e2)  # every 2nd episode fails
    assert (await prov.check_retrieval(e2, fail.ticket, now - 5)).state == "failed"
