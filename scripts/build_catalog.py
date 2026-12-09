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
from app.converted import ConvertedStore, apply_to_catalog
from app.episode_numbers import drop_cross_series_duplicates, renumber
from app.vod.classification import add_new_series
from app.providers.base import ProviderError
from app.providers.telegram_provider import TelegramProvider


def dedupe(episodes: list[CatalogEpisode]) -> tuple[list[CatalogEpisode], int]:
    """One entry per episode id and per video file (the bot sometimes sends the same video twice)."""
    seen_ids: set[str] = set()
    seen_files: set[tuple[str, int]] = set()
    out = []
    for e in episodes:
        if e.id in seen_ids or (e.show_id, e.doc_id) in seen_files:
            continue
        seen_ids.add(e.id)
        seen_files.add((e.show_id, e.doc_id))
        out.append(e)
    return out, len(episodes) - len(out)


def diff(before: list[CatalogEpisode], after: list[CatalogEpisode]) -> dict[str, int]:
    """What changed for the series that were read again, by (series, season, episode)."""
    key = lambda e: (e.show_id, e.season, e.episode)  # noqa: E731
    old = {key(e): e for e in before}
    new = {key(e): e for e in after}
    return {"added": len(new.keys() - old.keys()), "removed": len(old.keys() - new.keys()),
            "moved": sum(1 for k in new.keys() & old.keys() if new[k].message_id != old[k].message_id),
            "same": sum(1 for k in new.keys() & old.keys() if new[k].message_id == old[k].message_id)}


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
        names: dict[str, dict] = {}  # episode id -> the video's file name (states the real season/episode)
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
                names[ep.id] = {"file_name": video.file_name, "doc_id": video.doc_id}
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
    episodes, dupes = dedupe(episodes)
    episodes, _ = renumber(episodes, names)  # real season/episode where the file names state them
    if old is not None:
        # Replace only the series fetched successfully; keep the rest as they were.
        rebuilt = {sh.id for sh in done}
        report = diff([e for e in old.episodes if e.show_id in rebuilt], episodes)
        episodes = [e for e in old.episodes if e.show_id not in rebuilt] + episodes
        print(f"\nChanges in the {len(rebuilt)} series read: {report['added']} new, {report['removed']} gone "
              f"(deleted from the channel), {report['moved']} re-uploaded, {report['same']} unchanged, "
              f"{dupes} duplicate(s) dropped.")
        shows = sorted({**{sh.id: sh for sh in old.shows}, **{sh.id: sh for sh in shows}}.values(),
                       key=lambda sh: (sh.number is None, sh.number or 0))
    order = {sh.id: sh.number if sh.number is not None else 1 << 30 for sh in shows}
    episodes, crossed = drop_cross_series_duplicates(episodes, order)
    if crossed:
        print("Same video files listed under another series too (kept only in the first): "
              + ", ".join(f"/{sid[1:]}: {n}" for sid, n in crossed.items()))
    keep_epoch = old is not None and (partial or args.keep_epoch)
    epoch = old.epoch if keep_epoch else float(int(now // 60 * 60))
    catalog = Catalog(epoch=epoch, generated_at=now, shows=shows, episodes=episodes)
    converted = apply_to_catalog(catalog, ConvertedStore(s.converted_dir))  # keep browser-ready copies listed
    if converted:
        print(f"{converted} episode(s) listed with their converted MP4 copy.")
    save_catalog_file(catalog, s.catalog_file)

    # New series go to VOD, flagged for review, until someone classifies them (never VOD Young by default).
    with_eps = {e.show_id for e in episodes}
    added = add_new_series(s.vod_classification, "channel", [(sh.id, sh.title) for sh in shows if sh.id in with_eps])
    if added:
        print(f"New series to classify in {s.vod_classification.name} (shown in VOD until then): " + ", ".join(added))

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
