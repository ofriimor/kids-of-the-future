"""Make browser-ready MP4 copies of the episodes whose original browsers can't play.

    python -m scripts.convert_media probe                  # what each file is, and what would be done
    python -m scripts.convert_media run --show s2 --show s43   # convert (one file at a time)
    python -m scripts.convert_media run --limit 5
    python -m scripts.convert_media apply                  # list finished copies in config/catalog.json
    python -m scripts.convert_media status

Runs on the gateway computer, next to the running gateway:

* downloads each original through the local gateway (``/v1/range?bulk=1``: not
  kept in the viewers' memory cache, one piece at a time, and it pauses while
  many people are watching), never with a second Telegram connection;
* copies streams that browsers already play and re-encodes only what they
  don't (``app.media_convert``); the copy is checked with ffprobe before use;
* one job at a time (a lock file), ffmpeg at below-normal priority and with
  ``RKTV_CONVERT_THREADS`` threads, stops before the copies take
  ``RKTV_CONVERT_MAX_GB`` or the disk falls under ``RKTV_CONVERT_MIN_FREE_GB`` free;
* finished copies go to ``data/converted/<doc_id>.mp4`` and its index; a file
  already converted is never converted again. The original download is deleted.

After ``run``, the catalog is updated (``apply``); commit and push
config/catalog.json so the site lists the recovered episodes.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from app.catalog import Catalog, CatalogEpisode, load_catalog_file, save_catalog_file
from app.config import Settings, load_settings
from app.converted import ConvertedStore, apply_to_catalog
from app.gateway import AlreadyRunning, exclusive_lock
from app.media_convert import check_output, ffmpeg_args, find_tool, plan_conversion

PIECE = 16 * 1024 * 1024
PROBE_BYTES = 8 * 1024 * 1024
BUSY_STREAMS = 6  # pause downloading while this many viewers are being served
BELOW_NORMAL = 0x00004000


# ---------------------------------------------------------------- the local gateway
class Gateway:
    def __init__(self, s: Settings) -> None:
        self.base = f"http://127.0.0.1:{s.gateway_port}"
        self.token = s.telegram_gateway_token.get_secret_value()

    def _open(self, path: str, timeout: float = 120):
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.token}"})
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - fixed local address

    def active_streams(self) -> int:
        try:
            with self._open("/v1/stats", 10) as r:
                return int(json.load(r).get("active_streams", 0))
        except Exception:  # noqa: BLE001
            return 0

    def read(self, ep: CatalogEpisode, start: int, end: int) -> bytes:
        size = ep.source_size or ep.size
        q = urllib.parse.urlencode({"id": ep.id, "show_id": ep.show_id, "message_id": ep.message_id,
                                    "doc_id": ep.doc_id, "size": size, "start": start, "end": end, "bulk": 1})
        for attempt in range(6):
            try:
                with self._open(f"/v1/range?{q}") as r:
                    data = r.read()
                if len(data) == end - start + 1:
                    return data
                raise OSError(f"short read {len(data)}")
            except Exception as exc:  # noqa: BLE001 - retried with backoff
                wait = min(120, 5 * 2 ** attempt)
                print(f"    download problem ({exc}); retrying in {wait}s")
                time.sleep(wait)
        raise SystemExit("The gateway keeps failing; stopping. Run again later.")

    def download(self, ep: CatalogEpisode, dst: Path, limit: int | None = None) -> None:
        size = ep.source_size or ep.size
        total = min(size, limit) if limit else size
        with dst.open("wb") as f:
            pos = 0
            while pos < total:
                while self.active_streams() >= BUSY_STREAMS:
                    print(f"    {BUSY_STREAMS}+ viewers right now; waiting so they aren't slowed down")
                    time.sleep(30)
                end = min(pos + PIECE, total) - 1
                f.write(self.read(ep, pos, end))
                pos = end + 1


# ---------------------------------------------------------------- helpers
def candidates(catalog: Catalog, shows: list[str]) -> list[CatalogEpisode]:
    eps = [e for e in catalog.episodes if (not e.playable or e.source_size) and e.size > 0]
    return [e for e in eps if not shows or e.show_id in shows]


def ffprobe(probe_exe: str, path: Path) -> dict:
    out = subprocess.run([probe_exe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, timeout=300, creationflags=_low_priority())
    return json.loads(out.stdout or b"{}")


def _low_priority() -> int:
    return BELOW_NORMAL if sys.platform == "win32" else 0


def _peak_memory_mb(proc: subprocess.Popen) -> float | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("a", ctypes.c_size_t), ("b", ctypes.c_size_t), ("c", ctypes.c_size_t),
                        ("d", ctypes.c_size_t), ("e", ctypes.c_size_t), ("f", ctypes.c_size_t)]

        c = Counters()
        c.cb = ctypes.sizeof(c)
        if ctypes.WinDLL("psapi").GetProcessMemoryInfo(wintypes.HANDLE(int(proc._handle)), ctypes.byref(c), c.cb):
            return round(c.PeakWorkingSetSize / 1048576, 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def _cpu_seconds(proc: subprocess.Popen) -> float | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        t = [wintypes.FILETIME() for _ in range(4)]
        if ctypes.windll.kernel32.GetProcessTimes(wintypes.HANDLE(int(proc._handle)), *map(ctypes.byref, t)):
            ticks = sum((x.dwHighDateTime << 32) | x.dwLowDateTime for x in t[2:])
            return round(ticks / 1e7, 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def run_ffmpeg(args: list[str], timeout: float) -> dict:
    """Run ffmpeg at low priority; returns resource figures. Raises on failure."""
    t0 = time.monotonic()
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            creationflags=_low_priority(), preexec_fn=None if sys.platform == "win32" else lambda: os.nice(10))
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise RuntimeError("ffmpeg took too long") from None
    cpu, peak = _cpu_seconds(proc), _peak_memory_mb(proc)  # the handle stays open until proc is freed
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + err.decode(errors="replace").strip()[-400:])
    return {"seconds": round(time.monotonic() - t0, 1), "cpu_seconds": cpu, "peak_memory_mb": peak}


# ---------------------------------------------------------------- commands
def cmd_probe(s: Settings, catalog: Catalog, args) -> int:
    probe_exe = find_tool("ffprobe", s.ffmpeg_path)
    if not probe_exe:
        raise SystemExit("ffprobe not found (install FFmpeg)")
    gw, store = Gateway(s), ConvertedStore(s.converted_dir)
    tmp = s.converted_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    results_path = s.converted_dir / "probes.json"
    results = json.loads(results_path.read_text(encoding="utf-8")) if results_path.exists() else {}
    titles = {sh.id: sh.title for sh in catalog.shows}
    for ep in candidates(catalog, args.show)[: args.limit or None]:
        key = str(ep.doc_id)
        if key not in results:
            head = tmp / f"{ep.doc_id}.head"
            gw.download(ep, head, PROBE_BYTES)
            info = ffprobe(probe_exe, head)
            head.unlink(missing_ok=True)
            try:
                plan = plan_conversion(info)
                results[key] = {"episode_id": ep.id, "mime": ep.source_mime or ep.mime_type, **plan.__dict__,
                                "remux_only": plan.remux_only}
            except ValueError as exc:
                results[key] = {"episode_id": ep.id, "mime": ep.source_mime or ep.mime_type, "error": str(exc)}
            results_path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        r = results[key]
        done = "converted" if key in store.index() else ""
        print(f"{titles.get(ep.show_id, ep.show_id)} S{ep.season}E{ep.episode} [{r['mime']}] "
              f"{r.get('reason') or r.get('error')} {done}")
    return 0


def cmd_run(s: Settings, catalog: Catalog, args) -> int:
    ffmpeg, probe_exe = find_tool("ffmpeg", s.ffmpeg_path), find_tool("ffprobe", s.ffmpeg_path)
    if not ffmpeg or not probe_exe:
        raise SystemExit("ffmpeg/ffprobe not found (install FFmpeg)")
    store, gw = ConvertedStore(s.converted_dir), Gateway(s)
    tmp = s.converted_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    for stale in tmp.iterdir():  # left by an interrupted run
        stale.unlink(missing_ok=True)
    for stale in s.converted_dir.glob("*.part.mp4"):
        stale.unlink(missing_ok=True)
    titles = {sh.id: sh.title for sh in catalog.shows}
    todo = [e for e in candidates(catalog, args.show) if str(e.doc_id) not in store.index()]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(todo)} episode(s) to convert; {len(store.index())} already done.")
    done = failed = 0
    for n, ep in enumerate(todo, 1):
        size = ep.source_size or ep.size
        if store.total_bytes() + size > s.convert_max_gb * 1e9:
            print(f"Stopping: the copies would pass {s.convert_max_gb:g} GB (RKTV_CONVERT_MAX_GB).")
            break
        if shutil.disk_usage(s.converted_dir).free < s.convert_min_free_gb * 1e9 + 3 * size:
            print(f"Stopping: less than {s.convert_min_free_gb:g} GB would be left free (RKTV_CONVERT_MIN_FREE_GB).")
            break
        label = f"[{n}/{len(todo)}] {titles.get(ep.show_id, ep.show_id)} S{ep.season}E{ep.episode}"
        src, part = tmp / f"{ep.doc_id}.src", s.converted_dir / f"{ep.doc_id}.part.mp4"
        try:
            t0 = time.monotonic()
            gw.download(ep, src)
            download_s = time.monotonic() - t0
            info = ffprobe(probe_exe, src)
            plan = plan_conversion(info)
            print(f"{label}: {plan.container} {plan.width}x{plan.height}, {plan.reason}")
            budget = (plan.duration or 3600) * (4 if plan.video == "h264" else 0.5) + 600
            res = run_ffmpeg(ffmpeg_args(ffmpeg, src, part, plan, info, s.convert_threads, s.convert_preset), budget)
            out = ffprobe(probe_exe, part)
            problem = check_output(out, plan.duration)
            if problem:
                raise RuntimeError(f"copy rejected: {problem}")
            final = store.path(ep.doc_id)
            os.replace(part, final)
            entry = {
                "episode_id": ep.id, "size": final.stat().st_size, "source_size": size,
                "source_mime": ep.source_mime or ep.mime_type, "container": plan.container,
                "video": plan.video, "audio": plan.audio, "video_codec": plan.video_codec,
                "audio_codec": plan.audio_codec, "width": plan.width, "height": plan.height,
                "duration": float((out.get("format") or {}).get("duration") or plan.duration or 0),
                "download_seconds": round(download_s, 1), **res, "converted_at": int(time.time()),
            }
            store.save_entry(ep.doc_id, entry)
            speed = (entry["duration"] / res["seconds"]) if res["seconds"] else 0
            print(f"    done: {size / 1e6:.0f} MB -> {entry['size'] / 1e6:.0f} MB, download {download_s:.0f}s, "
                  f"ffmpeg {res['seconds']:.0f}s ({speed:.1f}x real time), peak memory {res['peak_memory_mb']} MB")
            done += 1
        except Exception as exc:  # noqa: BLE001 - one bad file doesn't stop the rest
            failed += 1
            print(f"{label}: FAILED: {exc}")
        finally:
            src.unlink(missing_ok=True)
            part.unlink(missing_ok=True)
    print(f"\nConverted {done}, failed {failed}. Copies: {len(store.index())} files, {store.total_bytes() / 1e9:.1f} GB.")
    return cmd_apply(s, catalog, args) if done else (1 if failed else 0)


def cmd_apply(s: Settings, catalog: Catalog, args) -> int:
    catalog = load_catalog_file(s.catalog_file) or catalog  # as it is now: it may have changed during a long run
    changed = apply_to_catalog(catalog, ConvertedStore(s.converted_dir))
    if changed:
        save_catalog_file(catalog, s.catalog_file)
    playable = sum(e.playable for e in catalog.episodes)
    print(f"Catalog: {changed} episode(s) now listed with their MP4 copy; {playable} of {len(catalog.episodes)} playable.")
    if changed:
        print("Next: git add config/catalog.json; git commit -m \"Recovered episodes\"; git push")
    return 0


def cmd_status(s: Settings, catalog: Catalog, args) -> int:
    store = ConvertedStore(s.converted_dir)
    index = store.index()
    left = [e for e in candidates(catalog, []) if str(e.doc_id) not in index]
    print(f"Converted: {len(index)} files, {store.total_bytes() / 1e9:.2f} GB in {s.converted_dir}")
    print(f"Still to convert: {len(left)}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.convert_media")
    ap.add_argument("command", choices=["probe", "run", "apply", "status"])
    ap.add_argument("--show", action="append", default=[], help="series id (s43); repeat for more")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)
    s = load_settings()
    catalog = load_catalog_file(s.catalog_file)
    if catalog is None:
        raise SystemExit("No catalog yet: run python -m scripts.build_catalog first")
    commands = {"probe": cmd_probe, "run": cmd_run, "apply": cmd_apply, "status": cmd_status}
    if args.command in ("probe", "run"):
        try:
            with exclusive_lock(s.converted_dir / "converter.lock"):
                return commands[args.command](s, catalog, args)
        except AlreadyRunning:
            raise SystemExit("Another conversion is already running.") from None
    return commands[args.command](s, catalog, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
