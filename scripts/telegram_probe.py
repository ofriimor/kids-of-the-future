"""Check the real bot connection and the parser, step by step.

    python -m scripts.telegram_probe            # catalog + episodes of series 33
    python -m scripts.telegram_probe 17         # catalog + episodes of series 17
    python -m scripts.telegram_probe 17 --download   # also test one real download

Prints what was parsed and saves the bot's raw replies to
.telegram/probe-output.txt (git-ignored) so the parser can be adjusted if the
real format differs. With --download, one episode is downloaded to a temporary
folder, checked for browser compatibility, and deleted again.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import tempfile
from pathlib import Path

from app.config import load_settings
from app.providers.base import ProviderError
from app.providers.telegram_provider import TelegramProvider


def section(title: str) -> None:
    print(f"\n=== {title} ===")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("series", nargs="?", type=int, default=33)
    ap.add_argument("--download", action="store_true", help="download one random episode, verify, delete")
    args = ap.parse_args()

    s = load_settings()
    provider = TelegramProvider(s)
    out = s.telegram_session.parent / "probe-output.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    raw: list[str] = []
    try:
        section(f"1. Catalog ({s.telegram_catalog_command})")
        try:
            shows = await provider.list_shows()
        except ProviderError as exc:
            print(f"FAILED: {exc}")
            return 1
        finally:
            if provider.last_report:
                raw.append(f"##### {s.telegram_catalog_command} pages: {provider.last_report.pages}")
                raw += provider.last_report.raw_texts
        print(f"Pages read: {provider.last_report.pages}")
        print(f"Series found: {len(shows)}")
        for show in shows:
            print(f"  {show.number:>4}  {show.title}")

        section(f"2. Episodes of series {args.series}")
        show_id = f"s{args.series}"
        if show_id not in {sh.id for sh in shows}:
            print(f"Series {args.series} is not in the parsed catalog.")
            return 1
        episodes = await provider.list_episodes(show_id)
        rep = provider.last_report
        raw.append(f"##### /{args.series} pages: {rep.pages}")
        raw += rep.raw_texts
        print(f"Pages read: {rep.pages}")
        print(f"Messages: {rep.messages}, videos: {rep.videos}, usable episodes: {len(episodes)}")
        if rep.estimated_duration:
            print(f"No duration in Telegram metadata: {rep.estimated_duration} "
                  f"(planned with an estimate; the real length is read after download)")
        if rep.buttons_without_video:
            print(f"Messages with buttons but no video (labels): {sorted(set(rep.buttons_without_video))[:10]}")
        for ep in episodes[:15]:
            mark = "~" if ep.duration_estimated else " "
            print(f"  S{ep.season:02d}E{ep.episode:02d}  {mark}{ep.duration_seconds / 60:5.1f} min  {ep.title}")
        if len(episodes) > 15:
            print(f"  ... and {len(episodes) - 15} more")

        if args.download and episodes:
            section("3. Download one random episode")
            from app.providers.demo_provider import find_ffmpeg
            from app.providers.ffmpeg_util import probe

            ep = random.choice(episodes)
            with tempfile.TemporaryDirectory(prefix="rktv-probe-") as tmp:
                dest = Path(tmp) / "probe.part"
                print(f"Downloading S{ep.season:02d}E{ep.episode:02d} ({ep.duration_seconds / 60:.1f} min)...")
                await provider.fetch_episode(ep.id, dest, max_bytes=s.max_file_bytes)
                head = dest.read_bytes()[:12]
                print(f"Size: {dest.stat().st_size / 1e6:.1f} MB, MP4 signature: {'OK' if head[4:8] == b'ftyp' else 'MISSING'}")
                from app.mp4info import mp4_duration

                real = mp4_duration(dest)
                print(f"Real duration from the file: {real / 60:.1f} min" if real else "Real duration: could not be read")
                ffmpeg = find_ffmpeg(s.ffmpeg_path)
                if ffmpeg:
                    c = await probe(ffmpeg, dest)
                    print(f"Codecs: video={c.video} audio={c.audio} browser-safe={c.browser_safe}")
            print("Temporary file deleted.")
        print("\nRaw replies saved to", out)
        return 0
    finally:
        out.write_text("\n\n".join(raw), encoding="utf-8")
        await provider.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
