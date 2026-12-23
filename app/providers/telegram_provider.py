"""TelegramProvider: episodes from a Telegram bot, via your own user account.

Use only with content you are authorized to retrieve and stream.

How it works
1. ``TelethonGateway`` connects with *your* user session (created once by
   ``python -m scripts.telegram_login``). The Bot API is not used: a bot
   cannot talk to another bot.
2. Catalog: send ``RKTV_TELEGRAM_CATALOG_COMMAND`` (default ``/normal``),
   collect the bot's replies until it is quiet, parse numbered series, and
   follow ``/normal__pageN`` links if present.
3. Episodes of series N: send ``/N``, collect video messages, follow
   ``/N__pageK`` links (bounded by ``RKTV_TELEGRAM_MAX_PAGES``). Only message
   *metadata* is read here; nothing is downloaded.
4. Download: re-fetch the one chosen message (fresh file reference), download
   it to the temporary workspace, then make it browser-ready with FFmpeg.

Only one command runs at a time (lock) and commands are paced, so replies
cannot interleave and the account stays well within Telegram's limits.
Flood waits are honored up to ``RKTV_TELEGRAM_FLOOD_WAIT_MAX_SECONDS``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.config import Settings
from app.models import Episode, Show
from app.providers.base import ContentProvider, EpisodeUnavailable, ProviderError
from app.providers.telegram_parsing import (
    BotMessage,
    VideoInfo,
    caption_title,
    find_next_pages,
    parse_catalog,
    parse_season_episode,
)

log = logging.getLogger(__name__)

PALETTE = ["#88d902", "#6a2bc4", "#27b7d3", "#ff7a1a", "#ff4f9a", "#4f9e00", "#ffd23f"]
LOGIN_HINT = "Run: python -m scripts.telegram_login"


class FloodWait(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"Telegram asked to wait {seconds:.0f}s")
        self.seconds = seconds


class Gateway(Protocol):
    async def start(self) -> None: ...
    async def send(self, text: str) -> int: ...
    async def fetch_since(self, min_id: int) -> list[BotMessage]: ...
    async def download(self, message_id: int, dest: Path, max_bytes: int) -> None: ...
    async def close(self) -> None: ...


# ---------------------------------------------------------------- Telethon gateway
class TelethonGateway:
    """The only code that touches Telethon. Converts its errors to ours."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = None
        self.bot = None

    async def start(self) -> None:
        if self.client is not None and self.client.is_connected():
            return
        s = self.settings
        if s.serverless and not s.telegram_direct_on_serverless:
            # Serverless instances each have their own address: a shared login gets revoked.
            raise ProviderError("No direct Telegram connections on a serverless host: use the gateway")
        if not s.telegram_api_id or not s.telegram_api_hash.get_secret_value():
            raise ProviderError("Set RKTV_TELEGRAM_API_ID and RKTV_TELEGRAM_API_HASH in .env")
        from telethon import TelegramClient

        session_string = s.telegram_session_string.get_secret_value().strip()
        if session_string:
            from telethon.sessions import StringSession

            try:
                session = StringSession(session_string)
            except Exception as exc:  # noqa: BLE001 - never echo the secret
                raise ProviderError("RKTV_TELEGRAM_SESSION_STRING is not a valid session string") from exc
        elif s.telegram_session.exists():
            session = str(s.telegram_session)
        else:
            raise ProviderError(f"No Telegram session yet. {LOGIN_HINT}")

        # flood_sleep_threshold=0: we handle FloodWait ourselves (bounded).
        self.client = TelegramClient(
            session, s.telegram_api_id, s.telegram_api_hash.get_secret_value(),
            flood_sleep_threshold=0, request_retries=3, connection_retries=5,
        )
        await self._guard(self.client.connect())
        if not await self._guard(self.client.is_user_authorized()):
            await self.close()
            raise ProviderError(f"Telegram session is not authorized or has expired. {LOGIN_HINT}")
        target = s.telegram_bot
        if target:  # optional: channel-only users don't need a bot
            entity = int(target) if target.lstrip("-").isdigit() else target.lstrip("@")
            self.bot = await self._guard(self.client.get_entity(entity))

    def _need_bot(self) -> None:
        if self.bot is None:
            raise ProviderError("Set RKTV_TELEGRAM_BOT in .env (bot username or numeric id)")

    async def _guard(self, awaitable):
        from telethon import errors

        try:
            return await awaitable
        except errors.FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc
        except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError,
                errors.AuthKeyDuplicatedError, errors.UserDeactivatedError, errors.UserDeactivatedBanError) as exc:
            raise ProviderError(f"Telegram session is no longer valid ({type(exc).__name__}). {LOGIN_HINT}") from exc
        except errors.RPCError as exc:
            raise ProviderError(f"Telegram error: {type(exc).__name__}") from exc
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            raise ProviderError(f"Telegram connection problem: {type(exc).__name__}") from exc

    async def send(self, text: str) -> int:
        await self.start()
        self._need_bot()
        msg = await self._guard(self.client.send_message(self.bot, text))
        return msg.id

    async def fetch_since(self, min_id: int) -> list[BotMessage]:
        await self.start()
        self._need_bot()
        msgs = await self._guard(self.client.get_messages(self.bot, min_id=min_id, limit=200))
        return [to_bot_message(m) for m in msgs if not m.out]

    async def download(self, message_id: int, dest: Path, max_bytes: int) -> None:
        await self.start()
        self._need_bot()
        msg = await self._guard(self.client.get_messages(self.bot, ids=message_id))
        if msg is None or msg.document is None:
            raise EpisodeUnavailable("Episode message is no longer available")
        size = (msg.file.size if msg.file else 0) or 0
        if size > max_bytes:
            raise EpisodeUnavailable("Episode exceeds the maximum file size")

        def progress(received: int, total: int) -> None:
            if received > max_bytes:
                raise EpisodeUnavailable("Episode exceeds the maximum file size")

        await self._guard(self.client.download_media(msg, file=str(dest), progress_callback=progress))

    async def menu_commands(self) -> list[tuple[str, str]]:
        """The bot's command menu as (command, description), read without messaging the bot."""
        from telethon.tl.functions.users import GetFullUserRequest

        self._need_bot()
        full = await self._guard(self.client(GetFullUserRequest(self.bot)))
        info = full.full_user.bot_info
        return [(c.command, c.description) for c in (info.commands if info else [])]

    async def close(self) -> None:
        if self.client is not None:
            with contextlib.suppress(Exception):
                await self.client.disconnect()
        self.client = None


def to_bot_message(m) -> BotMessage:
    """Telethon Message -> BotMessage (text, button labels, video metadata)."""
    buttons: list[str] = []
    markup = getattr(m, "reply_markup", None)
    for row in getattr(markup, "rows", None) or []:
        for b in getattr(row, "buttons", None) or []:
            if getattr(b, "text", None):
                buttons.append(b.text)
    video = None
    doc = getattr(m, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        f = m.file
        if mime.startswith("video/") or getattr(m, "video", None) is not None:
            video = VideoInfo(
                doc_id=doc.id,
                mime_type=mime,
                size=(f.size if f else 0) or 0,
                duration=float(f.duration) if f is not None and f.duration else None,
                file_name=f.name if f else None,
            )
    return BotMessage(id=m.id, text=m.message or "", buttons=buttons, video=video)


SEASON_BUTTON_RE = re.compile(r"^\s*עונה\s*(\d{1,3})\s*$")


def season_buttons(messages: list[BotMessage]) -> list[tuple[str, int]]:
    """Keyboard buttons such as "עונה 2" (the bot's season picker), in season order."""
    found: dict[int, str] = {}
    for m in messages:
        for b in m.buttons:
            if mt := SEASON_BUTTON_RE.match(b):
                found.setdefault(int(mt.group(1)), b)
    return [(label, n) for n, label in sorted(found.items())]


# ---------------------------------------------------------------- provider
@dataclass
class DiscoveryReport:
    command: str
    pages: list[str] = field(default_factory=list)
    messages: int = 0
    videos: int = 0
    estimated_duration: int = 0
    buttons_without_video: list[str] = field(default_factory=list)
    raw_texts: list[str] = field(default_factory=list)


class TelegramProvider(ContentProvider):
    name = "telegram"
    incremental = True  # the channel discovers series one at a time, in order

    def __init__(self, settings: Settings, gateway: Gateway | None = None) -> None:
        self.settings = settings
        self.gateway: Gateway = gateway or TelethonGateway(settings)
        self._lock = asyncio.Lock()
        self._last_command_at = 0.0
        self._shows: dict[str, Show] = {}
        self._refs: dict[str, int] = {}  # episode id -> message id to download from
        self._videos: dict[str, VideoInfo] = {}  # episode id -> file metadata (for the Vercel catalog)
        self.last_report: DiscoveryReport | None = None

    # ----------------------------------------------------------- bot dialogue
    async def _call(self, fn, *args):
        """Run a gateway call, honoring short flood waits (bounded)."""
        for attempt in range(3):
            try:
                return await fn(*args)
            except FloodWait as fw:
                if fw.seconds > self.settings.telegram_flood_wait_max_seconds or attempt == 2:
                    raise ProviderError(f"Telegram rate limit: wait {fw.seconds:.0f}s") from fw
                log.warning("Telegram flood wait %.0fs", fw.seconds)
                await asyncio.sleep(fw.seconds + 1)

    async def _command(self, text: str) -> list[BotMessage]:
        """Send one command and collect the bot's replies until it goes quiet."""
        s = self.settings
        loop = asyncio.get_running_loop()
        async with self._lock:
            wait = self._last_command_at + s.telegram_command_interval_seconds - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            sent_id = await self._call(self.gateway.send, text)
            self._last_command_at = loop.time()
            collected: dict[int, BotMessage] = {}
            deadline = loop.time() + s.telegram_response_timeout_seconds
            last_new = None
            while loop.time() < deadline:
                await asyncio.sleep(s.telegram_poll_seconds)
                for m in await self._call(self.gateway.fetch_since, sent_id):
                    if m.id not in collected:
                        collected[m.id] = m
                        last_new = loop.time()
                if last_new is not None and loop.time() - last_new >= s.telegram_quiet_seconds:
                    break
            if not collected:
                raise ProviderError(f"The bot did not answer {text} within {s.telegram_response_timeout_seconds:.0f}s")
            return [collected[k] for k in sorted(collected)]

    async def _command_with_pages(
        self, command: str, base: str | None = None
    ) -> tuple[list[BotMessage], DiscoveryReport]:
        """``base``: the name page links use (``/<base>__page2``); default: the command itself."""
        base = base or command.lstrip("/")
        report = DiscoveryReport(command=command)
        messages = await self._command(command)
        report.pages.append(command)
        seen_pages = {1}
        while True:
            texts = [m.all_text for m in messages]
            nxt = [p for p in find_next_pages(texts, base) if p not in seen_pages]
            if not nxt:
                break
            if len(seen_pages) >= self.settings.telegram_max_pages:
                log.warning("%s: stopping after %d pages (limit)", command, len(seen_pages))
                break
            page = nxt[0]
            seen_pages.add(page)
            page_cmd = f"/{base}__page{page}"
            report.pages.append(page_cmd)
            more = await self._command(page_cmd)
            known = {m.id for m in messages}
            messages += [m for m in more if m.id not in known]
        report.messages = len(messages)
        report.raw_texts = [m.all_text for m in messages if m.all_text.strip()]
        return messages, report

    # ----------------------------------------------------------- provider API
    async def list_shows(self) -> list[Show]:
        # The bot's command menu ("/17 או בוי", ...) lists the series without
        # sending it anything. Older bots answered a catalog command instead.
        catalog = await self._menu_catalog()
        if not catalog:
            messages, report = await self._command_with_pages(self.settings.telegram_catalog_command)
            self.last_report = report
            catalog = parse_catalog([m.all_text for m in messages])
        if not catalog:
            raise ProviderError("Could not find any series in the catalog reply (run the probe script)")
        self._shows = {
            f"s{num}": Show(id=f"s{num}", title=title, number=num, color=PALETTE[i % len(PALETTE)])
            for i, (num, title) in enumerate(catalog)
        }
        return list(self._shows.values())

    async def _menu_catalog(self) -> list[tuple[int, str]]:
        menu = getattr(self.gateway, "menu_commands", None)
        if menu is None:
            return []
        try:
            await self.gateway.start()
            commands = await menu()
        except Exception as exc:  # the menu is a shortcut; the catalog command still works
            log.info("Could not read the bot's command menu: %s", exc)
            return []
        return [(int(c), d.strip()) for c, d in commands if c.isdigit() and d.strip()]

    async def list_episodes(self, show_id: str) -> list[Episode]:
        show = self._shows.get(show_id)
        if show is None or show.number is None:
            raise EpisodeUnavailable(f"Unknown series {show_id}")
        messages, report = await self._command_with_pages(f"/{show.number}")
        seasons = [] if any(m.video for m in messages) else season_buttons(messages)
        season_of: dict[int, int] = {}  # message id -> season picked from the keyboard
        for label, season_no in seasons:
            # The bot asked "choose a season": press each season button in turn.
            more, more_report = await self._command_with_pages(label, base=str(show.number))
            report.pages += more_report.pages
            known = {m.id for m in messages}
            for m in more:
                if m.id not in known:
                    messages.append(m)
                    season_of[m.id] = season_no
        episodes: list[Episode] = []
        seen_docs: set[int] = set()
        known = sorted(m.video.duration for m in messages if m.video and m.video.duration)
        estimate = known[len(known) // 2] if known else self.settings.telegram_default_duration_minutes * 60
        for m in messages:
            v = m.video
            if v is None:
                if m.buttons:
                    report.buttons_without_video.extend(m.buttons)
                continue
            if v.doc_id in seen_docs:
                continue
            seen_docs.add(v.doc_id)
            report.videos += 1
            has_duration = bool(v.duration and v.duration > 0)
            if not has_duration:
                report.estimated_duration += 1  # real value is read from the file after download
            season, number = parse_season_episode(m.text)
            season = season or season_of.get(m.id)
            ep_id = f"{show_id}:d{v.doc_id}"
            episodes.append(
                Episode(
                    id=ep_id,
                    show_id=show_id,
                    show_title=show.title,
                    season=season or 1,
                    episode=number or len(episodes) + 1,
                    title=caption_title(m.text),
                    duration_seconds=min(v.duration if has_duration else estimate, 6 * 3600),
                    duration_estimated=not has_duration,
                )
            )
            self._refs[ep_id] = m.id
            self._videos[ep_id] = v
        self.last_report = report
        log.info("Series %s (%s): %d episode(s) on %d page(s); %d with estimated duration",
                 show.number, show.title, len(episodes), len(report.pages), report.estimated_duration)
        return episodes

    def episode_ref(self, episode_id: str) -> tuple[int, VideoInfo] | None:
        """(message id, file metadata) of a discovered episode, or None."""
        msg_id, video = self._refs.get(episode_id), self._videos.get(episode_id)
        return (msg_id, video) if msg_id is not None and video is not None else None

    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        show_id = episode_id.split(":", 1)[0]
        raw = destination.with_name(destination.name + ".raw")
        try:
            try:
                await self._download(episode_id, raw, max_bytes)
            except EpisodeUnavailable as exc:
                if "no longer available" not in str(exc):
                    raise
                # The bot's message is gone: ask for the series again (fresh
                # message ids for the same files), then retry once.
                await self.list_episodes(show_id)
                await self._download(episode_id, raw, max_bytes)
            await self._finalize(raw, destination)
        finally:
            with contextlib.suppress(OSError):
                raw.unlink()

    async def _download(self, episode_id: str, raw: Path, max_bytes: int) -> None:
        msg_id = self._refs.get(episode_id)
        if msg_id is None:
            raise EpisodeUnavailable("Episode message is no longer available")
        await self._call(self.gateway.download, msg_id, raw, max_bytes)
        if not raw.exists() or raw.stat().st_size == 0:
            raise ProviderError("Download produced no data")

    async def _finalize(self, raw: Path, destination: Path) -> None:
        s = self.settings
        if not s.telegram_remux:
            os.replace(raw, destination)
            return
        from app.providers.demo_provider import find_ffmpeg
        from app.providers.ffmpeg_util import make_browser_ready

        ffmpeg = find_ffmpeg(s.ffmpeg_path)
        if not ffmpeg:
            log.warning("FFmpeg not found: serving the file as downloaded (seeking may be slower)")
            os.replace(raw, destination)
            return
        mode = await make_browser_ready(
            ffmpeg, raw, destination, allow_transcode=s.telegram_transcode, timeout=s.download_timeout_seconds
        )
        log.info("Episode prepared for the browser (%s)", mode)

    async def aclose(self) -> None:
        await self.gateway.close()
