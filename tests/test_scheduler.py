import random

from app.scheduler import Scheduler
from tests.conftest import make_episodes


def make(eps, **kw) -> Scheduler:
    s = Scheduler(lookahead=kw.pop("lookahead", 5), rng=random.Random(1), **kw)
    s.set_catalog(eps)
    return s


def test_builds_contiguous_timeline_from_now():
    s = make(make_episodes({"a": 3, "b": 3}))
    s.advance(1000.0)
    assert len(s.upcoming) == 5
    assert s.current.start == 1000.0
    for prev, nxt in zip(s.upcoming, s.upcoming[1:]):
        assert nxt.start == prev.end


def test_never_repeats_episode_or_show_back_to_back_when_alternatives_exist():
    s = make(make_episodes({"a": 3, "b": 2, "c": 1}), lookahead=40)
    s.advance(0.0)
    for prev, nxt in zip(s.upcoming, s.upcoming[1:]):
        assert prev.episode.id != nxt.episode.id
        assert prev.episode.show_id != nxt.episode.show_id


def test_shuffle_mode_airs_each_series_in_episode_order():
    s = make(make_episodes({"a": 3, "b": 3}), lookahead=12, rotation="shuffle")
    s.advance(0.0)
    a_order = [x.episode.episode for x in s.upcoming if x.episode.show_id == "a"]
    assert a_order == [1, 2, 3, 1, 2, 3]


def test_single_episode_catalog_repeats_without_hanging():
    s = make(make_episodes({"a": 1}))
    s.advance(0.0)
    assert len(s.upcoming) == 5  # no alternative exists, so repetition is allowed


def test_empty_catalog_is_off_air():
    s = make([])
    s.advance(0.0)
    assert s.current is None


def test_automatic_transition_when_slot_ends():
    s = make(make_episodes({"a": 2, "b": 2}, duration=60))
    s.advance(0.0)
    first, second = s.upcoming[0], s.upcoming[1]
    s.advance(59.9)
    assert s.current.slot_id == first.slot_id
    s.advance(60.0)
    assert s.current.slot_id == second.slot_id
    assert first.episode.id in s.history
    assert len(s.upcoming) == 5  # lookahead refilled


def test_live_offset_calculation():
    s = make(make_episodes({"a": 2}, duration=1500))
    s.advance(18 * 3600.0)  # "18:00"
    cur = s.current
    assert cur.offset(18 * 3600.0 + 12 * 60) == 720.0  # joined at 18:12 -> minute 12
    assert cur.offset(0) == 0.0  # clamped
    assert cur.offset(10**9) == 1500.0  # clamped


def test_hold_keeps_start_at_now_until_on_air():
    s = make(make_episodes({"a": 2, "b": 2}))
    s.advance(100.0)
    s.hold(105.0)
    assert s.current.start == 105.0 and s.next.start == s.current.end
    s.go_on_air()
    s.hold(110.0)  # no effect once on air
    assert s.current.start == 105.0


def test_skip_current_and_cooldown():
    s = make(make_episodes({"a": 2, "b": 2}))
    s.advance(0.0)
    bad = s.current.episode.id
    s.mark_failed(bad, 10.0)
    s.skip_current(10.0)
    assert s.current.start == 10.0
    assert all(x.episode.id != bad for x in s.upcoming)


def test_too_many_failures_goes_off_air_instead_of_looping():
    s = make(make_episodes({"a": 2, "b": 2}), max_consecutive_failures=3, off_air_retry=60)
    s.advance(0.0)
    for _ in range(3):
        s.mark_failed(s.current.episode.id, 1.0)
        s.skip_current(1.0)
    assert s.current is None
    s.advance(30.0)
    assert s.current is None  # still off air
    s.advance(61.0)
    assert s.current is not None  # retries after the back-off (remaining episode)


def test_all_episodes_unavailable_means_off_air():
    eps = make_episodes({"a": 1, "b": 1})
    s = make(eps, max_consecutive_failures=99)
    s.advance(0.0)
    for e in eps:
        s.mark_failed(e.id, 0.0)
    s.skip_current(0.0)
    assert s.current is None


def test_persistence_round_trip_resumes_mid_episode():
    eps = make_episodes({"a": 2, "b": 2}, duration=600)
    s = make(eps)
    s.advance(0.0)
    s.go_on_air()
    saved = s.to_dict()
    cur_id = s.current.slot_id

    s2 = make(eps)
    assert s2.restore(saved)
    s2.advance(120.0)  # server restarted 2 minutes later
    assert s2.current.slot_id == cur_id
    assert s2.current.offset(120.0) == 120.0


def test_restore_after_long_downtime_starts_fresh_now():
    eps = make_episodes({"a": 2, "b": 2}, duration=60)
    s = make(eps)
    s.advance(0.0)
    saved = s.to_dict()
    s2 = make(eps)
    s2.restore(saved)
    s2.advance(100_000.0)
    assert s2.current.start == 100_000.0
    assert s2.current.resumed is True


def test_restore_drops_episodes_missing_from_catalog():
    eps = make_episodes({"a": 2, "b": 2})
    s = make(eps)
    s.advance(0.0)
    saved = s.to_dict()
    s2 = make([e for e in eps if e.id != saved["upcoming"][0]["episode"]["id"]])
    s2.restore(saved)
    assert s2.upcoming == []  # continuity lost -> rebuilt on next advance
    s2.advance(5.0)
    assert s2.current.start == 5.0


# ------------------------------------------------------- series_order rotation
def numbered(eps_per_show: dict[str, int], numbers: dict[str, int], **kw) -> Scheduler:
    s = Scheduler(lookahead=kw.pop("lookahead", 12), rng=random.Random(3), **kw)
    s.set_catalog(make_episodes(eps_per_show), numbers)
    return s


def test_series_air_in_numeric_order_with_gaps_and_wrap():
    # Ids deliberately sort differently from their numbers; 54 is missing.
    nums = {"z": 17, "a": 18, "m": 53, "b": 55}
    s = numbered({"z": 3, "a": 3, "m": 3, "b": 3}, nums, lookahead=10)
    s.advance(0.0)
    order = [x.episode.show_id for x in s.upcoming]
    assert order == ["z", "a", "m", "b", "z", "a", "m", "b", "z", "a"]


def test_random_episode_per_series_without_recent_repeats():
    s = numbered({"a": 4, "b": 4}, {"a": 1, "b": 2}, lookahead=24)
    s.advance(0.0)
    a_eps = [x.episode.id for x in s.upcoming if x.episode.show_id == "a"]
    # Every window of 4 consecutive picks from the same series has no repeats:
    for i in range(len(a_eps) - 3):
        assert len(set(a_eps[i : i + 4])) == 4
    assert a_eps[:4] != sorted(a_eps[:4]) or a_eps[4:8] != sorted(a_eps[4:8])  # actually random


def test_unavailable_series_is_skipped_and_rotation_continues():
    s = numbered({"a": 1, "b": 2, "c": 1}, {"a": 1, "b": 2, "c": 3}, lookahead=6, max_consecutive_failures=99)
    for ep in s.catalog.values():
        if ep.show_id == "b":
            s.mark_failed(ep.id, 0.0)
    s.advance(0.0)
    assert [x.episode.show_id for x in s.upcoming] == ["a", "c", "a", "c", "a", "c"]


def test_rotation_resumes_after_previous_series_left_catalog():
    s = numbered({"a": 1, "b": 1, "c": 1}, {"a": 1, "b": 2, "c": 3}, lookahead=2)
    s.advance(0.0)
    s.last_episode = s.catalog["b:s01e01"]
    s.upcoming.clear()
    s.set_catalog([e for e in s.catalog.values() if e.show_id != "b"], {"a": 1, "c": 3})
    s.advance(10.0)
    assert s.current.episode.show_id == "c"  # next number after the vanished 2


def test_series_order_state_survives_restart():
    eps = make_episodes({"a": 3, "b": 3})
    nums = {"a": 1, "b": 2}
    s = Scheduler(lookahead=4, rng=random.Random(5))
    s.set_catalog(eps, nums)
    s.advance(0.0)
    saved = s.to_dict()
    s2 = Scheduler(lookahead=6, rng=random.Random(5))
    s2.set_catalog(eps, nums)
    assert s2.restore(saved)
    assert {k: list(v) for k, v in s2.recent.items()} == saved["recent"]
    s2.advance(1.0)
    shows = [x.episode.show_id for x in s2.upcoming]
    assert all(x != y for x, y in zip(shows, shows[1:]))  # still alternating in order


def test_measured_duration_corrects_future_slots_only():
    eps = [e.model_copy(update={"duration_estimated": True, "duration_seconds": 1500})
           for e in make_episodes({"a": 2, "b": 2, "c": 2})]
    s = numbered({"a": 2, "b": 2, "c": 2}, {"a": 1, "b": 2, "c": 3}, lookahead=3)
    s.set_catalog(eps, {"a": 1, "b": 2, "c": 3})
    s.upcoming.clear()
    s.advance(0.0)
    cur, nxt = s.upcoming[0], s.upcoming[1]
    s.set_duration(nxt.episode.id, 1200.0)  # prefetched next episode measured
    assert nxt.episode.duration_seconds == 1200 and not nxt.episode.duration_estimated
    assert s.upcoming[2].start == nxt.start + 1200  # later slots moved
    s.go_on_air()
    s.set_duration(cur.episode.id, 900.0)  # already on air: timing untouched
    assert cur.end == 1500
    assert s.catalog[cur.episode.id].duration_seconds == 900  # but future picks use it


def test_measured_durations_survive_rediscovery_and_restart():
    est = [e.model_copy(update={"duration_estimated": True}) for e in make_episodes({"a": 2, "b": 2})]
    s = numbered({"a": 2, "b": 2}, {"a": 1, "b": 2}, lookahead=2)
    s.set_catalog(est, {"a": 1, "b": 2})
    s.set_duration("a:s01e01", 1234.0)
    s.set_catalog(est, {"a": 1, "b": 2})  # rediscovery sends estimates again
    assert s.catalog["a:s01e01"].duration_seconds == 1234
    saved = s.to_dict()
    s2 = numbered({"a": 2, "b": 2}, {"a": 1, "b": 2})
    s2.set_catalog(est, {"a": 1, "b": 2})
    s2.restore(saved)
    assert s2.catalog["a:s01e01"].duration_seconds == 1234 and not s2.catalog["a:s01e01"].duration_estimated
