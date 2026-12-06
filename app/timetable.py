"""A timetable computed from the clock alone (serverless mode).

On Vercel there is no process that runs between requests, so the channel
can't keep a schedule in memory. Instead the whole timetable is a pure
function of (catalog, time): every request, on any server instance, works out
the same "what is on now" with no stored state.

Programming is the same as the local channel's ``series_order`` rotation:
* Series air in ascending catalog number, one episode each, then wrap around
  (one pass over all series is a "round").
* Each series plays its episodes in a shuffled order, so an episode doesn't
  repeat until all of that series' episodes have had a turn. The shuffle is
  seeded by the series id and the cycle number, so it's the same everywhere.
"""

from __future__ import annotations

import bisect
import random

from app.catalog import Catalog, CatalogEpisode


class Timetable:
    def __init__(self, catalog: Catalog, *, seed: str = "rktv") -> None:
        self.epoch = catalog.epoch
        self.seed = seed
        by_show: dict[str, list[CatalogEpisode]] = {}
        for ep in catalog.episodes:
            if ep.playable:
                by_show.setdefault(ep.show_id, []).append(ep)
        for eps in by_show.values():
            eps.sort(key=lambda e: (e.season, e.episode, e.id))

        def order_key(show):
            return (show.number is None, show.number or 0, show.id)

        self.shows = [s for s in sorted(catalog.shows, key=order_key) if s.id in by_show]
        self._episodes = [by_show[s.id] for s in self.shows]
        self._orders: list[list[list[int]]] = [[] for _ in self.shows]
        self._round_starts: list[float] = [self.epoch]  # start time of round r

    @property
    def empty(self) -> bool:
        return not self.shows

    # ------------------------------------------------------------ selection
    def _order(self, s: int, cycle: int) -> list[int]:
        cache = self._orders[s]
        n = len(self._episodes[s])
        while len(cache) <= cycle:
            c = len(cache)
            order = list(range(n))
            random.Random(f"{self.seed}:{self.shows[s].id}:{c}").shuffle(order)
            # No back-to-back repeat across the boundary between two cycles.
            if cache and n > 1 and order[0] == cache[-1][-1]:
                order[0], order[1] = order[1], order[0]
            cache.append(order)
        return cache[cycle]

    def pick(self, s: int, round_index: int) -> CatalogEpisode:
        eps = self._episodes[s]
        cycle, pos = divmod(round_index, len(eps))
        return eps[self._order(s, cycle)[pos]]

    def _round_duration(self, r: int) -> float:
        return sum(self.pick(s, r).duration_seconds for s in range(len(self.shows)))

    # ------------------------------------------------------------ lookup
    def _round_at(self, t: float) -> int:
        starts = self._round_starts
        while starts[-1] <= t:
            starts.append(starts[-1] + self._round_duration(len(starts) - 1))
        return max(0, bisect.bisect_right(starts, t) - 1)

    def slots(self, now: float, count: int) -> list[tuple[CatalogEpisode, float]]:
        """The slot on air at ``now`` followed by the next ones: [(episode, start)]."""
        if self.empty or count <= 0:
            return []
        t = max(now, self.epoch)
        r = self._round_at(t)
        start = self._round_starts[r]
        s = 0
        while True:  # find the slot inside round r that contains t
            ep = self.pick(s, r)
            if start + ep.duration_seconds > t:
                break
            start += ep.duration_seconds
            s += 1
        out: list[tuple[CatalogEpisode, float]] = []
        while len(out) < count:
            ep = self.pick(s, r)
            out.append((ep, start))
            start += ep.duration_seconds
            s += 1
            if s == len(self.shows):
                s, r = 0, r + 1
        return out

    def slot_key(self, ep: CatalogEpisode, start: float) -> str:
        """A stable id for one airing (same on every server instance)."""
        return f"{ep.media_id}@{int(start)}"
