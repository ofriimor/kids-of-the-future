"""Build config/catalog.json for the Vercel deployment.

    python -m scripts.build_catalog            # every series in the bot's catalog
    python -m scripts.build_catalog 33 41      # only these series (merged into the file)
    python -m scripts.build_catalog --missing  # only series that have no episodes yet

Uses your local Telegram login (.telegram/rktv.session). Asks the bot for the
catalog and for every series, exactly like the local channel does, and saves
what it finds: show names, episode numbers, durations and message ids. No
video is downloaded and no secret is written to the file.

Stop the local server first (Ctrl+C): two programs talking to the bot at once
mix up its replies. A full run takes a while: the bot is asked politely and
the script pauses between series, because the bot stops sending videos for a
while if it is asked for too many at once. When that happens the script stops
by itself and keeps what it found; run it again later with --missing. Then commit and push config/catalog.json; Vercel
redeploys by itself.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from app.catalog import Catalog, CatalogEpisode, load_catalog_file, save_catalog_file
from app.config import load_settings
from app.providers.base import ProviderError
from app.providers.telegram_provider import TelegramProvider


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("series", nargs="*", type=int, help="series numbers to (re)build; default: all")
    ap.add_argument("--missing", action="store_true", help="only series with no episodes in the catalog yet")
    ap.add_argument("--pause", type=float, default=45.0, help="seconds to wait between series (default 45)")
    ap.add_argument("--keep-epoch", action="store_true",
                    help="keep the existing timetable anchor (default: when rebuilding everything, start fresh)")
    args = ap.parse_args(argv)

    s = load_settings(serverless=False)
    provider = TelegramProvider(s)
    old = load_catalog_file(s.catalog_file)
    try:
        print(f"Asking {s.telegram_bot} for the catalog ({s.telegram_catalog_command}) ...")
        shows = await provider.list_shows()
        print(f"  {len(shows)} series")
        wanted = [sh for sh in shows if not args.series or sh.number in args.series]
        if args.missing and old is not None:
            have = {e.show_id for e in old.episodes}
            wanted = [sh for sh in wanted if sh.id not in have]
        if not wanted:
            print("Nothing to do: no matching series.")
            return 1
        partial = bool(args.series or args.missing)

        episodes: list[CatalogEpisode] = []
        done: list = []
        empty_streak = 0
        for i, show in enumerate(wanted, 1):
            if i > 1 and args.pause:
                await asyncio.sleep(args.pause)
            try:
                eps = await provider.list_episodes(show.id)
            except ProviderError as exc:
                print(f"  [{i}/{len(wanted)}] /{show.number} {show.title}: skipped ({exc})")
                continue
            if not eps:
                empty_streak += 1
                print(f"  [{i}/{len(wanted)}] /{show.number} {show.title}: no videos")
                if empty_streak >= 3:
                    print("\nThe bot answered 3 series in a row without videos: it is probably holding")
                    print("videos back for a while. Keeping what was found; run again later with --missing.")
                    break
                continue
            empty_streak = 0
            done.append(show)
            kept = 0
            for ep in eps:
                ref = provider.episode_ref(ep.id)
                if ref is None:
                    continue
                msg_id, video = ref
                episodes.append(CatalogEpisode(
                    id=ep.id, show_id=ep.show_id, season=ep.season, episode=ep.episode, title=ep.title,
                    duration_seconds=ep.duration_seconds, duration_estimated=ep.duration_estimated,
                    message_id=msg_id, doc_id=video.doc_id, size=video.size, mime_type=video.mime_type,
                ))
                kept += episodes[-1].playable
            print(f"  [{i}/{len(wanted)}] /{show.number} {show.title}: {len(eps)} episode(s), {kept} playable in a browser")
    finally:
        await provider.aclose()

    now = time.time()
    if old is not None:
        # Replace only the series fetched successfully; keep the rest as they were.
        rebuilt = {sh.id for sh in done}
        episodes = [e for e in old.episodes if e.show_id not in rebuilt] + episodes
        shows = sorted({**{sh.id: sh for sh in old.shows}, **{sh.id: sh for sh in shows}}.values(),
                       key=lambda sh: (sh.number is None, sh.number or 0))
    keep_epoch = old is not None and (partial or args.keep_epoch)
    epoch = old.epoch if keep_epoch else float(int(now // 60 * 60))
    catalog = Catalog(epoch=epoch, generated_at=now, shows=shows, episodes=episodes)
    save_catalog_file(catalog, s.catalog_file)

    playable = sum(e.playable for e in episodes)
    have = {e.show_id for e in episodes}
    missing = [sh for sh in shows if sh.id not in have]
    if missing:
        print(f"Series still without episodes ({len(missing)}): " + " ".join(f"/{sh.number}" for sh in missing))
    print(f"\nSaved {s.catalog_file}: {len(episodes)} episode(s), {playable} playable.")
    if playable < len(episodes):
        print("Episodes that aren't MP4 are skipped on Vercel (it can't convert video).")
    print("Next: git add config/catalog.json; git commit -m \"Update catalog\"; git push")
    return 0 if playable else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
