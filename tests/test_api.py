import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import create_app
from app.media_response import RangeNotSatisfiable, TrackedFileResponse, parse_range
from app.video_manager import VideoManager
from tests.conftest import FAKE_MP4, FakeProvider, make_episodes


@pytest.fixture
def client(settings):
    app = create_app(settings, FakeProvider(make_episodes({"a": 2, "b": 2}, duration=3600)))
    with TestClient(app) as c:
        deadline = time.time() + 5
        while time.time() < deadline:
            if c.get("/api/channel/live").json()["status"] == "on_air":
                break
            time.sleep(0.05)
        yield c


def media_url(client) -> str:
    return client.get("/api/channel/live").json()["now"]["media"]["url"]


def test_health_and_shows(client):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["channel_status"] == "on_air" and h["catalog_episodes"] == 4
    shows = client.get("/api/shows").json()["shows"]
    assert {s["id"] for s in shows} == {"a", "b"}
    assert all(s["episode_count"] == 2 for s in shows)


def test_live_schedule_next(client):
    live = client.get("/api/channel/live").json()
    assert live["now"]["media"]["url"].startswith("/api/media/")
    assert live["next"]["media"] is None  # only the current item exposes a URL
    sched = client.get("/api/channel/schedule").json()["slots"]
    assert sched[0]["slot_id"] == live["now"]["slot_id"]
    assert client.get("/api/channel/next").json()["next"]["slot_id"] == live["next"]["slot_id"]


def test_full_file_without_range(client):
    r = client.get(media_url(client))
    assert r.status_code == 200
    assert r.content == FAKE_MP4
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["accept-ranges"] == "bytes"


def test_range_requests(client):
    url, n = media_url(client), len(FAKE_MP4)
    r = client.get(url, headers={"Range": "bytes=10-19"})
    assert r.status_code == 206
    assert r.content == FAKE_MP4[10:20]
    assert r.headers["content-range"] == f"bytes 10-19/{n}"
    assert r.headers["content-length"] == "10"

    r = client.get(url, headers={"Range": "bytes=-100"})
    assert r.status_code == 206 and r.content == FAKE_MP4[-100:]

    r = client.get(url, headers={"Range": f"bytes=100-{n * 2}"})
    assert r.content == FAKE_MP4[100:]

    r = client.get(url, headers={"Range": f"bytes={n}-"})
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{n}"

    r = client.get(url, headers={"Range": "bytes=0-1,5-6"})  # multi-range ignored
    assert r.status_code == 200


def test_head_request(client):
    r = client.head(media_url(client), headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.headers["content-length"] == "10" and r.content == b""


def test_concurrent_requests_and_reader_release(client):
    url = media_url(client)
    n = len(FAKE_MP4)

    def fetch(i):
        start = (i * 997) % (n - 50)
        r = client.get(url, headers={"Range": f"bytes={start}-{start + 49}"})
        return r.status_code, r.content == FAKE_MP4[start : start + 50]

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(fetch, range(40)))
    assert all(code == 206 and ok for code, ok in results)
    videos = client.app.state.channel.videos
    entry = videos.get(url.rsplit("/", 1)[1])
    assert entry.readers == 0  # every response released its reader


@pytest.mark.parametrize(
    "bad",
    ["..%2F..%2Fetc%2Fpasswd", "%2E%2E", "short", "a" * 65, "abc$def!ghi*jklmnopq", "C:%5CWindows%5Cwin.ini"],
)
def test_no_path_traversal_or_arbitrary_ids(client, bad):
    r = client.get(f"/api/media/{bad}")
    assert r.status_code == 404
    assert "error" in r.json()


def test_unknown_media_404(client):
    assert client.get("/api/media/" + "x" * 24).status_code == 404


def test_admin_restart_disabled_by_default(client):
    assert client.post("/api/channel/restart").status_code == 403


def test_admin_restart_requires_token(settings):
    s = settings.model_copy(update={"admin_token": SecretStr("s3cret-token")})
    with TestClient(create_app(s, FakeProvider())) as c:
        assert c.post("/api/channel/restart", headers={"X-Admin-Token": "nope"}).status_code == 401
        r = c.post("/api/channel/restart", headers={"X-Admin-Token": "s3cret-token"})
        assert r.status_code == 200


def test_index_served_with_security_headers(client):
    r = client.get("/")
    assert r.status_code == 200 and 'dir="rtl"' in r.text
    assert "content-security-policy" in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


def test_parse_range_unit():
    assert parse_range(None, 100, 10) is None
    assert parse_range("bytes=0-", 100, 10) == (0, 9)  # open range capped
    assert parse_range("bytes=95-", 100, 10) == (95, 99)
    assert parse_range("bytes=-5", 100, 10) == (95, 99)
    assert parse_range("bytes=5-2", 100, 10) is None
    assert parse_range("items=0-1", 100, 10) is None
    with pytest.raises(RangeNotSatisfiable):
        parse_range("bytes=100-", 100, 10)


@pytest.mark.anyio
async def test_reader_held_until_response_actually_finishes(settings):
    """The file must stay alive until the last byte is sent, not until the handler returns."""
    prov = FakeProvider()
    now = [0.0]
    vm = VideoManager(prov, settings, lambda: now[0])
    await vm.start()
    entry = vm.ensure(prov.episodes[0])
    await vm.wait_done(entry, 2)

    reader = vm.acquire(entry.media_id)
    resp = TrackedFileResponse(entry.path, size=entry.size, byte_range=None, on_close=lambda: vm.release(reader))
    first_chunk_sent, let_client_continue = asyncio.Event(), asyncio.Event()
    received = bytearray()

    async def receive():
        await asyncio.Event().wait()  # client never disconnects

    async def send(message):
        if message["type"] == "http.response.body":
            received.extend(message["body"])
            first_chunk_sent.set()
            await let_client_continue.wait()  # slow client

    task = asyncio.create_task(resp({"type": "http"}, receive, send))
    await first_chunk_sent.wait()
    vm.release_unneeded(set())  # episode is over
    now[0] = 1000.0
    await vm.collect_garbage()
    assert entry.path.exists(), "deleted while a response was still streaming"
    let_client_continue.set()
    await task
    assert bytes(received) == FAKE_MP4
    await vm.collect_garbage()
    assert not entry.path.exists()
    await vm.shutdown()


@pytest.mark.anyio
async def test_client_disconnect_releases_reader(settings):
    prov = FakeProvider(payload=FAKE_MP4 * 64)  # ~1 MiB so streaming takes several sends
    vm = VideoManager(prov, settings, lambda: 0.0)
    await vm.start()
    entry = vm.ensure(prov.episodes[0])
    await vm.wait_done(entry, 2)
    reader = vm.acquire(entry.media_id)
    resp = TrackedFileResponse(entry.path, size=entry.size, byte_range=None, on_close=lambda: vm.release(reader))
    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            disconnect.set()
            await asyncio.sleep(0.01)

    await asyncio.wait_for(resp({"type": "http"}, receive, send), 2)
    assert entry.readers == 0
    await vm.shutdown()


# ---------------------------------------------------------------- iOS home screen
def test_apple_touch_icon_and_home_screen_name(client):
    import json
    import struct

    for path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/static/apple-touch-icon.png"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", r.content[16:24]) == (180, 180)
        assert r.content[25] == 2  # RGB, no alpha: iOS would turn transparency black

    page = client.get("/").text
    assert '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">' in page
    assert '<meta name="apple-mobile-web-app-title" content="הילדים של העתיד">' in page
    assert '<link rel="icon" href="/static/favicon.png" type="image/png">' in page  # browser favicon unchanged
    assert client.get("/static/favicon.png").status_code == 200

    r = client.get("/site.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    manifest = json.loads(r.content)
    assert manifest["name"] == manifest["short_name"] == "הילדים של העתיד"
    assert {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"} in manifest["icons"]


def test_errors_are_never_cached(client):
    r = client.get("/static/no-such-file.png")
    assert r.status_code == 404 and r.headers["cache-control"] == "no-store"
