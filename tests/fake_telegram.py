"""A simulated bot conversation implementing the provider's Gateway protocol.

It mimics the flow described for the real bot: /normal -> numbered list,
/N -> video messages (+ "/N__pageK" links). It is NOT a recording of the real
bot; the probe script verifies the real format.
"""

from __future__ import annotations

from pathlib import Path

from app.providers.base import EpisodeUnavailable
from app.providers.telegram_parsing import BotMessage, VideoInfo
from app.providers.telegram_provider import FloodWait
from tests.conftest import FAKE_MP4


def video(doc_id: int, duration: float | None = 1500.0, caption: str = "", size: int = 50_000_000) -> BotMessage:
    return BotMessage(id=0, text=caption, video=VideoInfo(doc_id, "video/mp4", size, duration, f"{doc_id}.mp4"))


def text(t: str, buttons: list[str] | None = None) -> BotMessage:
    return BotMessage(id=0, text=t, buttons=buttons or [])


class FakeGateway:
    def __init__(self, script: dict[str, list[BotMessage]], payload: bytes = FAKE_MP4) -> None:
        self.script = script
        self.payload = payload
        self.history: list[tuple[int, bool, BotMessage]] = []  # (id, outgoing, msg)
        self.sent: list[str] = []
        self.downloads: list[int] = []
        self.flood_once: dict[str, float] = {}
        self.deleted: set[int] = set()
        self._next_id = 100

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def start(self) -> None:
        return None

    async def send(self, text_: str) -> int:
        if text_ in self.flood_once:
            raise FloodWait(self.flood_once.pop(text_))
        self.sent.append(text_)
        sent_id = self._new_id()
        self.history.append((sent_id, True, BotMessage(sent_id, text_)))
        for tmpl in self.script.get(text_, []):
            mid = self._new_id()
            self.history.append((mid, False, BotMessage(mid, tmpl.text, list(tmpl.buttons), tmpl.video)))
        return sent_id

    async def fetch_since(self, min_id: int) -> list[BotMessage]:
        return [m for (mid, out, m) in self.history if mid > min_id and not out and mid not in self.deleted]

    async def download(self, message_id: int, dest: Path, max_bytes: int) -> None:
        self.downloads.append(message_id)
        if message_id in self.deleted or not any(mid == message_id for mid, _, _ in self.history):
            raise EpisodeUnavailable("Episode message is no longer available")
        if len(self.payload) > max_bytes:
            raise EpisodeUnavailable("Episode exceeds the maximum file size")
        dest.write_bytes(self.payload)

    async def close(self) -> None:
        return None


def standard_script() -> dict[str, list[BotMessage]]:
    return {
        "/normal": [
            text("בחרו סדרה:\n17. או בוי\n18. אבא מטפלת\n19. אילת"),
            text("21. בת השוטר\n33. מחנה אבא\n\nדף הבא: /normal__page2"),
        ],
        "/normal__page2": [text("55. כרמאל\n56. השמיניה")],
        "/17": [video(1701, caption="או בוי עונה 1 פרק 1"), video(1702, caption="או בוי עונה 1 פרק 2")],
        "/18": [video(1801, caption="פרק 1"), video(1802, caption="פרק 2"), video(1803, caption="פרק 3")],
        "/19": [video(1901)],
        "/21": [text("אין פרקים זמינים כרגע")],
        "/33": [video(3301, caption="מחנה אבא S01E01"), video(3302, caption="S01E02"),
                text("דף הבא: /33__page2")],
        "/33__page2": [video(3303, caption="S01E03"), video(3304, duration=None), text("דף הבא: /33__page3")],
        "/33__page3": [video(3305, caption="S02E01"), text("חזרה: /33__page2")],  # link back: loop guard
        "/55": [video(5501)],
        "/56": [video(5601), video(5601)],  # same file twice: deduplicated
    }
