"""Season and episode numbers from what Telegram says about each video.

The bot's captions are usually empty, so the catalog first numbered episodes
by their position in the bot's list, all in season 1. The video's own file
name usually states the real numbers ("hahamama.S2E8_480P.mp4",
"אילת ע1 פ47+48.mp4"). ``renumber`` uses them, per series, only when that
gives every episode a distinct (season, episode): nothing is guessed, and a
series whose names don't settle it is left as it was. Episode ids don't
change, so links, "continue watching" and converted copies still match.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.catalog import CatalogEpisode
from app.providers.telegram_parsing import parse_file_name, parse_season_episode


@dataclass
class SeriesReport:
    show_id: str
    episodes: int
    from_names: int = 0
    changed: int = 0
    seasons_before: int = 1
    seasons_after: int = 1
    applied: bool = False
    reason: str = ""
    collisions: list[str] = field(default_factory=list)


def stated_numbers(text: str | None, file_name: str | None) -> tuple[int, int, int] | None:
    """(season, first, last) stated by the caption (both numbers) or else the file name."""
    season, number = parse_season_episode(text or "")
    if season and number is not None:
        return season, number, number
    return parse_file_name(file_name)


def renumber(episodes: list[CatalogEpisode], meta: dict[str, dict]) -> tuple[list[CatalogEpisode], list[SeriesReport]]:
    """``meta``: episode id -> {"text", "file_name", "doc_id"} as Telegram has them now."""
    by_show: dict[str, list[int]] = {}
    for i, ep in enumerate(episodes):
        by_show.setdefault(ep.show_id, []).append(i)
    out = list(episodes)
    reports = []
    for show_id, idx in by_show.items():
        rep = SeriesReport(show_id, len(idx), seasons_before=len({episodes[i].season for i in idx}))
        proposed: dict[int, tuple[int, int, int] | None] = {}
        for i in idx:
            ep, m = episodes[i], meta.get(episodes[i].id) or {}
            if m.get("doc_id") not in (None, ep.doc_id):  # the message now holds another file: don't trust it
                proposed[i] = None
                continue
            proposed[i] = stated_numbers(m.get("text"), m.get("file_name"))
        rep.from_names = sum(1 for v in proposed.values() if v)
        if not rep.from_names:
            rep.reason = "names don't state season and episode"
            reports.append(rep)
            continue
        final: dict[int, tuple[int, int]] = {}
        for i in idx:
            v = proposed[i]
            final[i] = (v[0], v[1]) if v else (episodes[i].season, episodes[i].episode)
        seen: dict[tuple[int, int], int] = {}
        for i in idx:
            if final[i] in seen:
                rep.collisions.append(f"S{final[i][0]}E{final[i][1]}")
            seen[final[i]] = i
        if rep.collisions:
            rep.reason = "names would give two episodes the same number: left as it was"
            reports.append(rep)
            continue
        for i in idx:
            ep, (season, number) = episodes[i], final[i]
            v = proposed[i]
            title = ep.title
            if v and v[2] > v[1] and not title:
                title = f"פרקים {v[1]}–{v[2]}"
            if (season, number, title) != (ep.season, ep.episode, ep.title):
                out[i] = ep.model_copy(update={"season": season, "episode": number, "title": title})
                rep.changed += 1
        rep.applied = True
        rep.seasons_after = len({out[i].season for i in idx})
        reports.append(rep)
    return out, reports


def drop_cross_series_duplicates(episodes: list[CatalogEpisode], order: dict[str, int]
                                 ) -> tuple[list[CatalogEpisode], dict[str, int]]:
    """The same video file listed under two series (the bot sent one series' files for another):
    keep it only in the first series by the bot's numbering. Returns (episodes, dropped per series)."""
    owner: dict[int, str] = {}
    for ep in sorted(episodes, key=lambda e: order.get(e.show_id, 1 << 30)):
        owner.setdefault(ep.doc_id, ep.show_id)
    dropped: dict[str, int] = {}
    kept = []
    for ep in episodes:
        if owner[ep.doc_id] == ep.show_id:
            kept.append(ep)
        else:
            dropped[ep.show_id] = dropped.get(ep.show_id, 0) + 1
    return kept, dropped
