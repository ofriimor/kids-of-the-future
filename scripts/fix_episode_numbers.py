"""Correct season/episode numbers in config/catalog.json from the videos' own file names.

    python -m scripts.fix_episode_numbers            # show what would change
    python -m scripts.fix_episode_numbers --write    # and save it
    python -m scripts.fix_episode_numbers --refresh  # ask Telegram again (else data/episode_meta.json)

Asks the running gateway (``/v1/messages``, 100 at a time, paced) for each
episode's caption and file name, then ``app.episode_numbers.renumber``: a
series changes only if its names give every episode a distinct number. Also
drops videos listed under two series (kept in the first). Episode ids stay
the same. Then commit and push config/catalog.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

from app.catalog import load_catalog_file, save_catalog_file
from app.config import load_settings
from app.episode_numbers import drop_cross_series_duplicates, renumber


def fetch_meta(s, catalog) -> dict[str, dict]:
    token = s.telegram_gateway_token.get_secret_value()
    by_msg: dict[int, dict] = {}
    ids = [e.message_id for e in catalog.episodes]
    for i in range(0, len(ids), 100):
        url = f"http://127.0.0.1:{s.gateway_port}/v1/messages?ids=" + ",".join(map(str, ids[i:i + 100]))
        for attempt in range(6):
            try:
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 - local gateway
                    for m in json.load(r)["messages"]:
                        by_msg[m["id"]] = m
                break
            except urllib.error.URLError:
                time.sleep(30 * (attempt + 1))  # Telegram asked to slow down
        time.sleep(8)
    return {e.id: by_msg.get(e.message_id, {}) for e in catalog.episodes}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.fix_episode_numbers")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args(argv)
    s = load_settings()
    catalog = load_catalog_file(s.catalog_file)
    cache = s.converted_dir.parent / "episode_meta.json"
    if args.refresh or not cache.exists():
        meta = fetch_meta(s, catalog)
        cache.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        meta = json.loads(cache.read_text(encoding="utf-8"))
    titles = {sh.id: sh.title for sh in catalog.shows}
    order = {sh.id: sh.number if sh.number is not None else 1 << 30 for sh in catalog.shows}
    episodes, dropped = drop_cross_series_duplicates(catalog.episodes, order)
    for sid, n in dropped.items():
        print(f"{titles.get(sid, sid)}: {n} video(s) belong to another series; removed here")
    episodes, reports = renumber(episodes, meta)
    for r in sorted(reports, key=lambda r: order.get(r.show_id, 0)):
        state = "corrected" if r.applied and r.changed else ("already right" if r.applied else f"unchanged: {r.reason}")
        extra = f" ({', '.join(r.collisions)})" if r.collisions else ""
        print(f"{titles.get(r.show_id, r.show_id)}: {r.episodes} episodes, {r.changed} renumbered, "
              f"seasons {r.seasons_before} -> {r.seasons_after}; {state}{extra}")
    changed = sum(r.changed for r in reports)
    print(f"\n{changed} episode(s) renumbered, {sum(dropped.values())} duplicate(s) removed.")
    if args.write and (changed or dropped):
        catalog.episodes = episodes
        save_catalog_file(catalog, s.catalog_file)
        print(f"Saved {s.catalog_file}. Next: commit and push it.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
