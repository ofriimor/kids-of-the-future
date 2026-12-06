"""Build config/catalog.json for the Vercel deployment.

    python -m scripts.build_catalog            # every series in the bot's catalog
    python -m scripts.build_catalog 33 41      # only these series (merged into the file)

Uses your local Telegram login (.telegram/rktv.session). Asks the bot for the
catalog and for every series, exactly like the local channel does, and saves
what it finds: show names, episode numbers, durations and message ids. No
video is downloaded and no secret is written to the file.

Stop the local server first (Ctrl+C): two programs talking to the bot at once
mix up its replies. A full run takes a while (the bot is asked politely, a
few seconds per page). Then commit and push config/catalog.json; Vercel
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
        if args.series and not wanted:
            print("None of those series numbers are in the catalog.")
            return 1

        episodes: list[CatalogEpisode] = []
        for i, show in enumerate(wanted, 1):
            try:
                eps = await provider.list_episodes(show.id)
            except ProviderError as exc:
                print(f"  [{i}/{len(wanted)}] /{show.number} {show.title}: skipped ({exc})")
                continue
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
    if args.series and old is not None:
        # Partial rebuild: replace only the requested series.
        rebuilt = {sh.id for sh in wanted}
        episodes = [e for e in old.episodes if e.show_id not in rebuilt] + episodes
        shows = sorted({**{sh.id: sh for sh in old.shows}, **{sh.id: sh for sh in shows}}.values(),
                       key=lambda sh: (sh.number is None, sh.number or 0))
    keep_epoch = old is not None and (args.series or args.keep_epoch)
    epoch = old.epoch if keep_epoch else float(int(now // 60 * 60))
    catalog = Catalog(epoch=epoch, generated_at=now, shows=shows, episodes=episodes)
    save_catalog_file(catalog, s.catalog_file)

    playable = sum(e.playable for e in episodes)
    print(f"\nSaved {s.catalog_file}: {len(episodes)} episode(s), {playable} playable.")
    if playable < len(episodes):
        print("Episodes that aren't MP4 are skipped on Vercel (it can't convert video).")
    print("Next: git add config/catalog.json; git commit -m \"Update catalog\"; git push")
    return 0 if playable else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
