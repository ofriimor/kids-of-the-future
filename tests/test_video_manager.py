import asyncio

import pytest

from app.cleanup import WorkspaceError
from app.models import MediaState
from app.video_manager import MediaNotFound, MediaNotReady, VideoManager
from tests.conftest import FakeProvider, make_episodes

pytestmark = pytest.mark.anyio


async def started(provider, settings, clock=None) -> VideoManager:
    vm = VideoManager(provider, settings, clock or (lambda: 0.0))
    await vm.start()
    return vm


async def test_download_is_atomic_and_partial_file_never_served(settings):
    gate = asyncio.Event()
    prov = FakeProvider(gate=gate)
    vm = await started(prov, settings)
    entry = vm.ensure(prov.episodes[0])
    for _ in range(50):
        if entry.part_path.exists():
            break
        await asyncio.sleep(0.01)
    assert entry.state == MediaState.DOWNLOADING
    assert entry.part_path.exists() and not entry.path.exists()
    with pytest.raises(MediaNotReady):
        vm.acquire(entry.media_id)
    gate.set()
    assert await vm.wait_done(entry, 2) == MediaState.READY
    assert entry.path.exists() and not entry.part_path.exists()
    assert entry.path.name == f"{entry.media_id}.mp4"  # opaque id, not episode name
    await vm.shutdown()


async def test_failed_download_retries_then_fails_and_cleans_partial(settings):
    prov = FakeProvider(fail_ids={"a:s01e01"})
    vm = await started(prov, settings)
    entry = vm.ensure(prov.episodes[0])
    assert await vm.wait_done(entry, 2) == MediaState.FAILED
    assert prov.fetch_calls.count("a:s01e01") == settings.download_retries + 1
    assert not entry.part_path.exists() and not entry.path.exists()
    await vm.shutdown()


async def test_unavailable_episode_is_not_retried(settings):
    prov = FakeProvider(unavailable_ids={"a:s01e01"})
    vm = await started(prov, settings)
    entry = vm.ensure(prov.episodes[0])
    assert await vm.wait_done(entry, 2) == MediaState.FAILED
    assert prov.fetch_calls.count("a:s01e01") == 1
    await vm.shutdown()


async def test_rejects_non_mp4_and_oversized_files(settings):
    vm = await started(FakeProvider(payload=b"<html>not a video</html>"), settings)
    e = vm.ensure(make_episodes({"a": 1})[0])
    assert await vm.wait_done(e, 2) == MediaState.FAILED
    assert "MP4" in e.error
    await vm.shutdown()

    big = b"\x00\x00\x00\x18ftyp" + b"\0" * (settings.max_file_bytes + 10)
    vm = await started(FakeProvider(payload=big), settings)
    e = vm.ensure(make_episodes({"a": 1})[0])
    assert await vm.wait_done(e, 5) == MediaState.FAILED
    assert not e.part_path.exists()
    await vm.shutdown()


async def test_file_not_deleted_while_reader_active(settings):
    now = [0.0]
    prov = FakeProvider()
    vm = await started(prov, settings, clock=lambda: now[0])
    entry = vm.ensure(prov.episodes[0])
    await vm.wait_done(entry, 2)
    reader = vm.acquire(entry.media_id)
    vm.release_unneeded(set())
    assert entry.state == MediaState.FINISHED
    now[0] = 100.0  # grace period long gone
    await vm.collect_garbage()
    assert entry.path.exists(), "must not delete a file that is still being served"
    vm.release(reader)
    await vm.collect_garbage()
    assert not entry.path.exists()
    assert vm.get(entry.media_id) is None
    with pytest.raises(MediaNotFound):
        vm.acquire(entry.media_id)
    await vm.shutdown()


async def test_finished_media_respects_grace_period(settings):
    now = [0.0]
    prov = FakeProvider()
    vm = await started(prov, settings, clock=lambda: now[0])
    entry = vm.ensure(prov.episodes[0])
    await vm.wait_done(entry, 2)
    vm.release_unneeded(set())
    now[0] = settings.delete_grace_seconds - 1
    vm.release(vm.acquire(entry.media_id))  # lagging viewer may still read
    await vm.collect_garbage()
    assert entry.path.exists()
    now[0] = settings.delete_grace_seconds + 1
    with pytest.raises(MediaNotFound):
        vm.acquire(entry.media_id)
    await vm.collect_garbage()
    assert not entry.path.exists()
    await vm.shutdown()


async def test_unused_prefetch_is_cancelled_and_partial_removed(settings):
    gate = asyncio.Event()
    prov = FakeProvider(gate=gate)
    vm = await started(prov, settings)
    entry = vm.ensure(prov.episodes[0])
    await asyncio.sleep(0.05)
    assert entry.part_path.exists()
    vm.release_unneeded(set())
    await asyncio.gather(entry.task, return_exceptions=True)
    assert entry.task.cancelled()
    assert not entry.part_path.exists()
    assert vm.for_episode(prov.episodes[0].id) is None
    await vm.shutdown()


async def test_concurrent_download_limit(settings):
    gate = asyncio.Event()
    prov = FakeProvider(gate=gate)
    vm = await started(prov, settings)  # max_concurrent_downloads = 1
    e1, e2 = vm.ensure(prov.episodes[0]), vm.ensure(prov.episodes[1])
    await asyncio.sleep(0.05)
    assert prov.fetch_calls == [prov.episodes[0].id]
    assert e2.state == MediaState.QUEUED
    gate.set()
    assert await vm.wait_done(e2, 2) == MediaState.READY
    assert e1.state == MediaState.READY
    await vm.shutdown()


async def test_ensure_is_idempotent(settings):
    prov = FakeProvider()
    vm = await started(prov, settings)
    a = vm.ensure(prov.episodes[0])
    b = vm.ensure(prov.episodes[0])
    assert a is b
    await vm.wait_done(a, 2)
    assert prov.fetch_calls == [prov.episodes[0].id]
    await vm.shutdown()


async def test_startup_removes_stale_files_from_a_crash(settings):
    vm = await started(FakeProvider(), settings)
    stale_mp4 = vm.media_dir / "crashleftover.mp4"
    stale_part = vm.media_dir / "crashleftover.part"
    stale_mp4.write_bytes(b"x")
    stale_part.write_bytes(b"x")
    vm2 = await started(FakeProvider(), settings)  # simulates the next process start
    assert not stale_mp4.exists() and not stale_part.exists()
    await vm2.shutdown()


async def test_shutdown_deletes_everything(settings):
    prov = FakeProvider()
    vm = await started(prov, settings)
    e = vm.ensure(prov.episodes[0])
    await vm.wait_done(e, 2)
    await vm.shutdown()
    assert list(vm.media_dir.iterdir()) == []


async def test_refuses_foreign_directory_as_workspace(settings, tmp_path):
    foreign = tmp_path / "my-videos"
    foreign.mkdir()
    (foreign / "family.mp4").write_bytes(b"precious")
    vm = VideoManager(FakeProvider(), settings.model_copy(update={"workspace_dir": foreign}))
    with pytest.raises(WorkspaceError):
        await vm.start()
    assert (foreign / "family.mp4").exists()


async def test_garbage_collector_removes_orphans(settings):
    vm = await started(FakeProvider(), settings)
    orphan = vm.media_dir / "orphan.part"
    orphan.write_bytes(b"x")
    await vm.collect_garbage()
    assert not orphan.exists()
    await vm.shutdown()
