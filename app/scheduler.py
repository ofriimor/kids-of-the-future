"""Broadcast scheduler: a timeline of back-to-back slots anchored to the server clock.

Pure logic with no I/O: every method takes ``now`` explicitly, which keeps it
deterministic and easy to test. The ChannelService drives it once per tick.

Selection rules, rotation="series_order" (default, the channel concept)
* Series air in ascending order of their catalog number (gaps such as a
  missing 54 are simply not there), wrapping from the last back to the first.
* For each series one *random* episode is chosen, avoiding that series'
  recently selected episodes until all of them have had a turn.
* A series with no available episode is skipped; the rotation moves on.

Selection rules, rotation="shuffle"
* Shows rotate randomly: the same show is not picked twice in a row when
  another show is available.
* Each show advances through its episodes in season/episode order.

Both modes
* The same episode is never scheduled twice in a row when an alternative exists.
* Episodes that failed to download are put on a cooldown and skipped.
* Too many consecutive failures -> the channel goes off-air for a while instead
  of retrying in a tight loop.
"""

from __future__ import annotations

import random
import uuid
from collections import deque

from app.models import Episode, Slot

STATE_VERSION = 1


class Scheduler:
    def __init__(
        self,
        *,
        lookahead: int = 6,
        rotation: str = "series_order",
        failure_cooldown: float = 600.0,
        max_consecutive_failures: int = 5,
        off_air_retry: float = 60.0,
        rng: random.Random | None = None,
    ) -> None:
        self.lookahead = lookahead
        if rotation not in ("series_order", "shuffle"):
            raise ValueError(f"Unknown rotation {rotation!r}")
        self.rotation = rotation
        self.failure_cooldown = failure_cooldown
        self.max_consecutive_failures = max_consecutive_failures
        self.off_air_retry = off_air_retry
        self.rng = rng or random.Random()

        self.catalog: dict[str, Episode] = {}
        self._by_show: dict[str, list[Episode]] = {}
        self.upcoming: list[Slot] = []  # upcoming[0] is the current slot
        self.history: deque[str] = deque(maxlen=50)
        self.pointers: dict[str, int] = {}
        self.recent: dict[str, deque[str]] = {}  # per-series recently selected episodes
        self.show_order: dict[str, int] = {}
        # Series known to exist but whose episodes are still being discovered.
        # The ordered rotation waits at a pending series instead of skipping it.
        self.pending: set[str] = set()
        # Real durations measured from downloaded files (episode id -> seconds).
        self.measured: dict[str, float] = {}
        self.last_episode: Episode | None = None
        self.unavailable: dict[str, float] = {}  # episode id -> cooldown end
        self.consecutive_failures = 0
        self.off_air_until = 0.0
        self.dirty = False

    # ------------------------------------------------------------------ catalog
    def set_catalog(self, episodes: list[Episode], show_order: dict[str, int] | None = None) -> None:
        """``show_order`` maps show id -> catalog number. Shows without a number
        go after numbered ones, alphabetically by id."""
        # Keep numbers of series that left the catalog, so the rotation can
        # still continue "after" them.
        self.show_order = {**self.show_order, **(show_order or {})}
        episodes = [self._with_measured(e) for e in episodes]
        self.catalog = {e.id: e for e in episodes}
        by_show: dict[str, list[Episode]] = {}
        for e in episodes:
            by_show.setdefault(e.show_id, []).append(e)
        for eps in by_show.values():
            eps.sort(key=lambda e: (e.season, e.episode, e.id))
        self._by_show = dict(sorted(by_show.items(), key=lambda kv: self._sort_key(kv[0])))
        before = len(self.upcoming)
        self.upcoming = [s for s in self.upcoming if s.episode.id in self.catalog]
        if len(self.upcoming) != before:
            self._rechain(0)
            self.dirty = True

    def _with_measured(self, ep: Episode) -> Episode:
        real = self.measured.get(ep.id)
        if real is None:
            return ep
        return ep.model_copy(update={"duration_seconds": real, "duration_estimated": False})

    def set_duration(self, episode_id: str, seconds: float) -> None:
        """Replace an estimated/old duration with the measured one.

        Slots already on air keep their timing; slots not yet on air get the
        real duration and every later slot moves accordingly.
        """
        if not 0 < seconds <= 6 * 3600:
            return
        ep = self.catalog.get(episode_id)
        if ep is not None and not ep.duration_estimated and abs(ep.duration_seconds - seconds) < 1:
            self.measured.setdefault(episode_id, ep.duration_seconds)
            return
        self.measured[episode_id] = seconds
        if ep is not None:
            new = self._with_measured(ep)
            self.catalog[episode_id] = new
            eps = self._by_show.get(new.show_id, [])
            for i, e in enumerate(eps):
                if e.id == episode_id:
                    eps[i] = new
        first_changed = None
        for i, slot in enumerate(self.upcoming):
            if slot.episode.id == episode_id and not slot.on_air:
                slot.episode = self._with_measured(slot.episode)
                first_changed = i if first_changed is None else first_changed
        if first_changed is not None:
            self._rechain(first_changed + 1)
        self.dirty = True

    # ---------------------------------------------------------------- accessors
    @property
    def current(self) -> Slot | None:
        return self.upcoming[0] if self.upcoming else None

    @property
    def next(self) -> Slot | None:
        return self.upcoming[1] if len(self.upcoming) > 1 else None

    # ----------------------------------------------------------------- selection
    def _sort_key(self, show_id: str) -> tuple[int, str]:
        return (self.show_order.get(show_id, 10**9), show_id)

    def _eligible(self, ep: Episode, now: float) -> bool:
        return self.unavailable.get(ep.id, 0.0) <= now

    def pick(self, now: float, previous: Episode | None) -> Episode | None:
        if self.rotation == "series_order":
            return self._pick_in_series_order(now, previous)
        return self._pick_shuffled(now, previous)

    def _pick_in_series_order(self, now: float, previous: Episode | None) -> Episode | None:
        sequence = sorted(set(self._by_show) | self.pending, key=self._sort_key)
        if not sequence:
            return None
        start = 0  # no history: begin with the lowest-numbered series
        if previous is not None:
            prev_key = self._sort_key(previous.show_id)
            # First series strictly after the previous one (works even if the
            # previous series has since disappeared from the catalog).
            start = next((i for i, sid in enumerate(sequence) if self._sort_key(sid) > prev_key), 0)
        for k in range(len(sequence)):
            show_id = sequence[(start + k) % len(sequence)]
            if show_id not in self._by_show:
                return None  # pending discovery: extend the timeline later
            episodes = self._by_show[show_id]
            eligible = [e for e in episodes if self._eligible(e, now)]
            if not eligible:
                continue  # series unavailable right now: advance to the next one
            not_previous = [e for e in eligible if previous is None or e.id != previous.id] or eligible
            recent = self.recent.get(show_id, ())
            fresh = [e for e in not_previous if e.id not in recent] or not_previous
            ep = self.rng.choice(fresh)
            window = min(len(episodes) - 1, 50)
            if window > 0:
                memory = self.recent.get(show_id)
                if memory is None or memory.maxlen != window:
                    memory = deque(memory or (), maxlen=window)
                    self.recent[show_id] = memory
                memory.append(ep.id)
            return ep
        return None

    def _pick_shuffled(self, now: float, previous: Episode | None) -> Episode | None:
        shows = [sid for sid, eps in self._by_show.items() if any(self._eligible(e, now) for e in eps)]
        if not shows:
            return None
        eligible_total = sum(1 for e in self.catalog.values() if self._eligible(e, now))
        preferred = [s for s in shows if previous is None or s != previous.show_id] or shows
        self.rng.shuffle(preferred)
        for show_id in preferred:
            eps = self._by_show[show_id]
            start = self.pointers.get(show_id, 0) % len(eps)
            for k in range(len(eps)):
                idx = (start + k) % len(eps)
                ep = eps[idx]
                if not self._eligible(ep, now):
                    continue
                if previous is not None and ep.id == previous.id and eligible_total > 1:
                    continue
                self.pointers[show_id] = idx + 1
                return ep
        return None

    def _extend(self, now: float) -> None:
        while len(self.upcoming) < self.lookahead:
            prev_slot = self.upcoming[-1] if self.upcoming else None
            previous = prev_slot.episode if prev_slot else self.last_episode
            ep = self.pick(now, previous)
            if ep is None:
                return
            start = prev_slot.end if prev_slot else now
            self.upcoming.append(Slot(slot_id=uuid.uuid4().hex[:12], episode=ep, start=start))
            self.dirty = True

    def _rechain(self, index: int) -> None:
        for i in range(max(index, 1), len(self.upcoming)):
            self.upcoming[i].start = self.upcoming[i - 1].end

    # -------------------------------------------------------------- time flow
    def advance(self, now: float) -> None:
        """Retire slots whose end time has passed and keep the lookahead full."""
        if now < self.off_air_until:
            if self.upcoming:
                self.upcoming.clear()
                self.dirty = True
            return
        resumed = False
        while self.upcoming and self.upcoming[0].end <= now:
            done = self.upcoming.pop(0)
            self.history.append(done.episode.id)
            self.last_episode = done.episode
            self.dirty = True
            resumed = resumed or not self.upcoming
        was_empty = not self.upcoming
        self._extend(now)
        if was_empty and self.upcoming and resumed:
            # Every slot of the saved timeline is in the past (server was down
            # for a long time): start fresh *now* rather than pretending.
            self.upcoming[0].resumed = True

    def hold(self, now: float) -> None:
        """Current slot's media is not ready yet: keep its start at ``now`` (standby)."""
        cur = self.current
        if cur and not cur.on_air and cur.start != now:
            cur.start = now
            self._rechain(1)
            self.dirty = True

    def go_on_air(self) -> None:
        cur = self.current
        if cur and not cur.on_air:
            cur.on_air = True
            self.consecutive_failures = 0
            self.dirty = True

    def mark_failed(self, episode_id: str, now: float) -> None:
        self.unavailable[episode_id] = now + self.failure_cooldown
        self.consecutive_failures += 1
        self.dirty = True
        if self.consecutive_failures >= self.max_consecutive_failures:
            self.off_air_until = now + self.off_air_retry
            self.consecutive_failures = 0
            self.upcoming.clear()

    def skip_current(self, now: float) -> None:
        """Drop the current slot (e.g. its download failed); the next one starts now."""
        if self.upcoming:
            self.upcoming.pop(0)
        self._drop_unavailable(now, keep_current=False)
        if self.upcoming:
            self.upcoming[0].start = now
            self.upcoming[0].on_air = False
            self._rechain(1)
        self.dirty = True
        self.advance(now)

    def drop_upcoming_episode(self, episode_id: str, now: float) -> None:
        """Remove a failed prefetch from the future part of the timeline."""
        before = len(self.upcoming)
        self.upcoming = self.upcoming[:1] + [s for s in self.upcoming[1:] if s.episode.id != episode_id]
        if len(self.upcoming) != before:
            self._rechain(1)
            self.dirty = True
        self._extend(now)

    def _drop_unavailable(self, now: float, keep_current: bool) -> None:
        head = self.upcoming[:1] if keep_current else []
        rest = self.upcoming[1:] if keep_current else self.upcoming
        self.upcoming = head + [s for s in rest if self._eligible(s.episode, now)]

    def restart(self, now: float) -> None:
        self.upcoming.clear()
        self.off_air_until = 0.0
        self.consecutive_failures = 0
        self.unavailable.clear()
        self.dirty = True
        self.advance(now)

    # ------------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {
            "version": STATE_VERSION,
            "upcoming": [s.model_dump() for s in self.upcoming],
            "history": list(self.history),
            "pointers": self.pointers,
            "recent": {k: list(v) for k, v in self.recent.items()},
            "measured": self.measured,
            "last_episode": self.last_episode.id if self.last_episode else None,
        }

    def restore(self, data: dict) -> bool:
        """Restore a saved timeline. Must be called after ``set_catalog``."""
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return False
        try:
            slots = [Slot.model_validate(s) for s in data.get("upcoming", [])]
        except Exception:
            return False
        for k, v in dict(data.get("measured", {})).items():
            if isinstance(k, str) and isinstance(v, (int, float)) and 0 < v <= 6 * 3600:
                self.measured[k] = float(v)
        for ep_id, ep in list(self.catalog.items()):
            self.catalog[ep_id] = self._with_measured(ep)
        for eps in self._by_show.values():
            eps[:] = [self.catalog.get(e.id, e) for e in eps]
        # Re-bind episodes to the current catalog (metadata may have changed).
        restored: list[Slot] = []
        for s in slots:
            ep = self.catalog.get(s.episode.id)
            if ep is None:
                break  # timeline continuity is lost after a missing episode
            if ep.duration_estimated and not s.episode.duration_estimated:
                ep = ep.model_copy(update={"duration_seconds": s.episode.duration_seconds,
                                           "duration_estimated": False})
            restored.append(s.model_copy(update={"episode": ep}))
        self.upcoming = restored
        self._rechain(1)
        self.history.extend(h for h in data.get("history", []) if isinstance(h, str))
        self.pointers = {k: int(v) for k, v in dict(data.get("pointers", {})).items() if k in self._by_show}
        self.recent = {}
        for show_id, ids in dict(data.get("recent", {})).items():
            eps = self._by_show.get(show_id)
            if eps and len(eps) > 1 and isinstance(ids, list):
                window = min(len(eps) - 1, 50)
                self.recent[show_id] = deque((i for i in ids if isinstance(i, str)), maxlen=window)
        last = data.get("last_episode")
        self.last_episode = self.catalog.get(last) if isinstance(last, str) else None
        self.dirty = False
        return True
