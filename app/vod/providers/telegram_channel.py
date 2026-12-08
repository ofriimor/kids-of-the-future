"""Telegram channel provider: videos posted in a channel you control.

Reads the channel's history through the official Telegram client API
(Telethon, with your own login) and streams files in byte ranges, nothing is
saved to disk. Post each episode as a video with a caption such as::

    #pixel_adventures עונה 2 פרק 3
    The pilot

* Series: the first hashtag (``show_from: "hashtag"``, default) or the first
  caption line before " | " (``show_from: "caption"``). Optional
  ``show_titles`` maps a hashtag to a display title.
* Season / episode: "עונה N", "פרק N" or S01E02 in the caption.
* Expiry: messages with an auto-delete timer expire when Telegram deletes them.

Options: ``channel`` (username like "@mychannel" or numeric id, required),
``show_from``, ``show_titles``, ``max_messages`` (default 5000).
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator
from typing import Literal

from pydantic import BaseModel, Field

from app.providers.base import ProviderError
from app.providers.telegram_parsing import parse_season_episode
from app.providers.telegram_provider import FloodWait, TelethonGateway
from app.telegram_stream import _ReferenceExpired, iter_document_range
from app.vod.models import DiscoveredEpisode, DiscoveredShow, StoredEpisode
from app.vod.providers.base import MediaInfo, MediaUnavailable, ProviderCapabilities, ProviderRateLimited, VodProvider, VodProviderError

HASHTAG = re.compile(r"#([\w֐-׿]{1,64})")
PALETTE = ["#6a2bc4", "#ff7a1a", "#4f9e00", "#27b7d3", "#ff4f9a", "#3b1478"]
PLAYABLE = {"video/mp4", "video/quicktime", "video/x-m4v"}
MESSAGE_TTL = 30 * 60


class ChannelOptions(BaseModel):
    channel: str = Field(min_length=2, max_length=128)
    show_from: Literal["hashtag", "caption"] = "hashtag"
    show_titles: dict[str, str] = Field(default_factory=dict)
    max_messages: int = Field(5000, ge=1, le=100_000)


def caption_show(caption: str, show_from: str) -> str | None:
    if show_from == "hashtag":
        m = HASHTAG.search(caption)
        return m.group(1) if m else None
    first = next((ln for ln in caption.splitlines() if ln.strip()), "")
    name = first.split(" | ", 1)[0].strip()
    return name or None


def caption_title(caption: str) -> str:
    lines = [ln.strip() for ln in caption.splitlines() if ln.strip()]
    rest = [ln for ln in lines[1:] if not HASHTAG.fullmatch(ln)]
    return rest[0][:200] if rest else ""


class TelegramChannelProvider(VodProvider):
    type = "telegram_channel"
    capabilities = ProviderCapabilities(official_api=True, server_retrieval=True, expiring_urls=True)

    def __init__(self, config, ctx, gateway: TelethonGateway | None = None) -> None:
        super().__init__(config, ctx)
        self.opts = ChannelOptions.model_validate(config.options)
        self.gateway = gateway or TelethonGateway(ctx.settings)
        self._entity = None
        self._lock = asyncio.Lock()
        self._messages: dict[int, tuple[object, float]] = {}

    async def _client(self):
        async with self._lock:
            try:
                await self.gateway.start()
                if self._entity is None:
                    target = self.opts.channel
                    ref = int(target) if target.lstrip("-").isdigit() else target.lstrip("@")
                    self._entity = await self.gateway._guard(self.gateway.client.get_entity(ref))
            except FloodWait as fw:
                raise ProviderRateLimited(fw.seconds) from fw
            except ProviderError as exc:
                raise VodProviderError(str(exc)) from exc
        return self.gateway.client

    async def discover(self) -> list[DiscoveredShow]:
        client = await self._client()
        shows: dict[str, list[DiscoveredEpisode]] = {}
        try:
            async for m in client.iter_messages(self._entity, limit=self.opts.max_messages):
                doc = getattr(m, "document", None)
                mime = (getattr(doc, "mime_type", "") or "").lower() if doc else ""
                if doc is None or mime not in PLAYABLE:
                    continue
                caption = m.message or ""
                show = caption_show(caption, self.opts.show_from)
                if not show:
                    continue
                season, number = parse_season_episode(caption)
                f = m.file
                ttl = getattr(m, "ttl_period", None)
                shows.setdefault(show, []).append(DiscoveredEpisode(
                    external_id=f"m{m.id}",
                    season=season or 1,
                    number=number or 0,
                    title=caption_title(caption) or (f"פרק {number}" if number else ""),
                    duration_seconds=float(f.duration) if f is not None and f.duration else None,
                    size=(f.size if f else 0) or 0,
                    mime_type="video/mp4",
                    expires_at=m.date.timestamp() + ttl if ttl else None,
                    ref={"msg_id": m.id, "doc_id": doc.id},
                ))
        except FloodWait as fw:
            raise ProviderRateLimited(fw.seconds) from fw
        except Exception as exc:  # telethon errors -> ours, without leaking details
            from telethon import errors

            if isinstance(exc, errors.FloodWaitError):
                raise ProviderRateLimited(exc.seconds) from exc
            raise VodProviderError(f"Reading the channel failed: {type(exc).__name__}") from exc

        out = []
        for i, (key, eps) in enumerate(sorted(shows.items())):
            eps.sort(key=lambda e: (e.season, e.number or 10**6, e.ref["msg_id"]))
            for j, ep in enumerate(eps, 1):  # unnumbered posts: channel order
                if not ep.number:
                    ep.number = j
            out.append(DiscoveredShow(
                external_id=key,
                title=self.opts.show_titles.get(key, key.replace("_", " ")),
                color=PALETTE[i % len(PALETTE)],
                episodes=eps,
            ))
        return out

    async def _message(self, episode: StoredEpisode, refresh: bool = False):
        msg_id = int(episode.ref.get("msg_id", 0))
        cached = self._messages.get(msg_id)
        if cached and not refresh and time.monotonic() - cached[1] < MESSAGE_TTL:
            return cached[0]
        client = await self._client()
        msg = await client.get_messages(self._entity, ids=msg_id)
        doc = getattr(msg, "document", None) if msg is not None else None
        if doc is None or doc.id != episode.ref.get("doc_id"):
            raise MediaUnavailable("The post was deleted or replaced")
        self._messages[msg_id] = (msg, time.monotonic())
        return msg

    async def media_info(self, episode: StoredEpisode) -> MediaInfo:
        msg = await self._message(episode)
        return MediaInfo(size=msg.file.size or episode.size)

    async def open_range(self, episode: StoredEpisode, start: int, end: int) -> AsyncIterator[bytes]:
        for attempt in (1, 2):
            msg = await self._message(episode, refresh=attempt == 2)
            client = await self._client()
            try:
                async for chunk in iter_document_range(client, msg.document, msg.file.size, start, end):
                    yield chunk
                    start += len(chunk)
                return
            except _ReferenceExpired:
                if attempt == 2:
                    raise VodProviderError("Telegram file reference keeps expiring") from None
            except ProviderError as exc:
                raise VodProviderError(str(exc)) from exc

    async def aclose(self) -> None:
        await self.gateway.close()
