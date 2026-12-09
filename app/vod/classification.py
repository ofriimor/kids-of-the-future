"""Audience classification for the two libraries: VOD (general) and VOD Young.

config/classification.json holds one entry per series, per provider:
section, confidence, reasoning, metadata, a review flag and an optional manual
override. The rule that keeps the kids' library safe lives here, in one place:
a series is in VOD Young only when it was classified there with enough
confidence and nobody flagged it, or when a person set the override.
Everything else (unknown, uncertain, flagged) goes to VOD.

Sync adds an entry for every new series it meets (unclassified, flagged for
review) and never changes an existing entry, so overrides survive.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

Section = Literal["vod", "vod_young"]
SECTIONS: tuple[str, ...] = ("vod", "vod_young")
YOUNG_MIN_CONFIDENCE = 0.8

_NIQQUD = re.compile(r"[֑-ׇ]")
_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_PUNCT = re.compile(r"[\"'`׳״”“’‘.,:;!?\-–—_/\\|*+]+")
_SPACE = re.compile(r"\s+")


def normalize_title(title: str) -> str:
    """Compare titles, not spelling: no niqqud, quotes, brackets, punctuation or extra spaces."""
    t = unicodedata.normalize("NFKC", title or "")
    t = _NIQQUD.sub("", t)
    t = _BRACKETS.sub(" ", t)
    t = _PUNCT.sub("", t)
    return _SPACE.sub(" ", t).strip().casefold()


class Classification(BaseModel):
    title: str = ""
    alt_titles: list[str] = Field(default_factory=list)
    section: Section = "vod"
    confidence: float = Field(0.0, ge=0, le=1)
    genre: str | None = None
    broadcaster: str | None = None
    year: int | None = None
    age_rating: str | None = None
    reasoning: str = "Not classified yet."
    sources: list[str] = Field(default_factory=list)
    needs_review: bool = True
    override: Section | None = None

    @property
    def effective_section(self) -> Section:
        if self.override:
            return self.override
        if self.section == "vod_young" and self.confidence >= YOUNG_MIN_CONFIDENCE and not self.needs_review:
            return "vod_young"
        return "vod"


UNKNOWN = Classification()


class Classifier:
    def __init__(self, providers: dict[str, dict[str, Classification]] | None = None) -> None:
        self.providers = providers or {}
        self._by_title: dict[str, Classification] = {}
        for entries in self.providers.values():
            for c in entries.values():
                for name in [c.title, *c.alt_titles]:
                    if name:
                        self._by_title.setdefault(normalize_title(name), c)

    @classmethod
    def load(cls, path: Path) -> "Classifier":
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls({pid: {key: Classification(**v) for key, v in entries.items()}
                    for pid, entries in raw.get("providers", {}).items()})

    def lookup(self, provider_id: str, external_id: str, title: str) -> Classification:
        """By the source's own id first, then by title (also across sources: one series, one section)."""
        c = self.providers.get(provider_id, {}).get(external_id)
        if c is not None:
            return c
        return self._by_title.get(normalize_title(title), UNKNOWN)


def add_new_series(path: Path, provider_id: str, shows: list[tuple[str, str]]) -> list[str]:
    """Add an unclassified, flagged entry for each (external_id, title) not in the file yet.

    Existing entries (and their overrides) are never touched. Returns the titles added.
    """
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"providers": {}}
    entries = raw.setdefault("providers", {}).setdefault(provider_id, {})
    known = {normalize_title(n) for e in entries.values() for n in [e.get("title", ""), *e.get("alt_titles", [])]}
    added = []
    for external_id, title in shows:
        if external_id in entries or normalize_title(title) in known:
            continue
        entries[external_id] = Classification(title=title).model_dump()
        known.add(normalize_title(title))
        added.append(title)
    if added:
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return added
