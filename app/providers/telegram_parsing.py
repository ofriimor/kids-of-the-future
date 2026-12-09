"""Parsing of bot replies. Pure functions, no Telegram dependency.

The bot's exact text format has not been observed by the author of this code,
so the parser is deliberately tolerant. Run ``python -m scripts.telegram_probe``
to see what it extracts from the real replies (raw text is saved too), and
adjust the patterns here if needed.

Accepted catalog line shapes (one series per line), for example::

    17. או בוי
    /17 או בוי
    או בוי - /17
    17) או בוי /17
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# "/33" but not "/33__page2" and not "/33abc"
SERIES_COMMAND_RE = re.compile(r"(?<![\w/])/(\d{1,5})(?![\w])")
# "/33__page2", "/normal__page3"
PAGE_COMMAND_RE = re.compile(r"(?<![\w/])/([A-Za-z0-9]+)__page(\d{1,4})(?![\w])")
LEADING_NUMBER_RE = re.compile(r"^\s*(\d{1,5})\s*[.):\-–—]\s*(.+)$")
EDGE_JUNK = " \t-–—:|•·*_~.,>\u200f\u200e"

SEASON_RES = [re.compile(r"עונה\s*(\d{1,3})"), re.compile(r"\b[Ss](\d{1,3})\s*[Ee]\d{1,4}\b")]
EPISODE_RES = [re.compile(r"פרק\s*(\d{1,4})"), re.compile(r"\b[Ss]\d{1,3}\s*[Ee](\d{1,4})\b")]


@dataclass(frozen=True)
class VideoInfo:
    doc_id: int  # Telegram document id: stable when the bot re-sends the same file
    mime_type: str
    size: int
    duration: float | None
    file_name: str | None = None


@dataclass
class BotMessage:
    id: int
    text: str = ""
    buttons: list[str] = field(default_factory=list)
    video: VideoInfo | None = None

    @property
    def all_text(self) -> str:
        return "\n".join([self.text, *self.buttons])


def _clean_title(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(EDGE_JUNK)
    return text[:120]


def parse_catalog(texts: list[str]) -> list[tuple[int, str]]:
    """Return [(number, title)] sorted by number; first occurrence of a number wins."""
    found: dict[int, str] = {}
    for text in texts:
        for raw in text.splitlines():
            line = raw.strip()
            if not line or PAGE_COMMAND_RE.search(line):
                continue
            number: int | None = None
            title = line
            cmd = SERIES_COMMAND_RE.search(line)
            if cmd:
                number = int(cmd.group(1))
                title = SERIES_COMMAND_RE.sub(" ", line)
            lead = LEADING_NUMBER_RE.match(title)
            if lead and (number is None or int(lead.group(1)) == number):
                number = int(lead.group(1))
                title = lead.group(2)
            title = _clean_title(title)
            if number is None or not title or title.isdigit():
                continue
            found.setdefault(number, title)
    return sorted(found.items())


def find_next_pages(texts: list[str], base: str) -> list[int]:
    """Page numbers offered for ``base`` (e.g. "33" -> [2] for "/33__page2")."""
    pages = set()
    for text in texts:
        for m in PAGE_COMMAND_RE.finditer(text):
            if m.group(1) == base:
                pages.add(int(m.group(2)))
    return sorted(pages)


def parse_season_episode(caption: str) -> tuple[int | None, int | None]:
    season = episode = None
    for rx in SEASON_RES:
        if m := rx.search(caption):
            season = int(m.group(1))
            break
    for rx in EPISODE_RES:
        if m := rx.search(caption):
            episode = int(m.group(1))
            break
    return season, episode


# Season/episode in a video's file name: "hahamama.S2E8_480P.mp4", "kadabra.S1E1+2_720P.mp4",
# "נתי מדיה אילת ע1 פ47+48.mp4", "האי ע.2.פ45.avi", "עיר_המלאכים_עונה_1_פרק_51_....mp4"
FILE_SEASON_EPISODE_RES = [
    re.compile(r"(?<![A-Za-z])[Ss](\d{1,2}) ?[Ee](\d{1,3})(?: ?[+&-] ?[Ee]?(\d{1,3}))?(?!\d)"),
    re.compile(r"(?<![א-ת])ע ?\.? ?(\d{1,2}) ?\.? ?פ ?\.? ?(\d{1,3})(?: ?\+ ?(\d{1,3}))?(?!\d)"),
    re.compile(r"עונה ?(\d{1,2}) ?-? ?פרק ?(\d{1,3})(?: ?\+ ?(\d{1,3}))?(?!\d)"),
]


def parse_file_name(name: str | None) -> tuple[int, int, int] | None:
    """(season, first episode, last episode) from a video file name, or None if it doesn't say.

    Only names that state both the season and the episode count: a bare number
    in a file name ("BH 25.mp4", "Rec 003.mp4") is not trusted.
    """
    if not name:
        return None
    text = re.sub(r"[_.]+", " ", name.rsplit(".", 1)[0] if "." in name else name)
    text = re.sub(r"\s+", " ", text)
    for rx in FILE_SEASON_EPISODE_RES:
        if m := rx.search(text):
            season, first = int(m.group(1)), int(m.group(2))
            last = int(m.group(3)) if m.group(3) else first
            first, last = min(first, last), max(first, last)
            if season >= 1 and last - first <= 3:
                return season, first, last
    return None


def caption_title(caption: str) -> str:
    first = next((ln for ln in caption.splitlines() if ln.strip()), "")
    first = SERIES_COMMAND_RE.sub(" ", PAGE_COMMAND_RE.sub(" ", first))
    return _clean_title(first)
