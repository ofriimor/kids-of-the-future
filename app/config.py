"""Application settings.

Every setting can be overridden with an environment variable named
``RKTV_<FIELD_NAME_IN_UPPER_CASE>`` (for example ``RKTV_MAX_FILE_SIZE_MB=300``),
either in the shell or in a local ``.env`` file (never committed to Git).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, Field, SecretStr

try:  # python-dotenv is optional at runtime
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PREFIX = "RKTV_"


class Settings(BaseModel):
    # --- content -----------------------------------------------------------
    provider: str = Field("demo", pattern=r"^(demo|http|telegram)$")
    shows_config: Path = PROJECT_ROOT / "config" / "shows.json"
    authorized_sources: Path = PROJECT_ROOT / "config" / "authorized_sources.json"
    ffmpeg_path: str = ""  # empty = use the ffmpeg bundled with imageio-ffmpeg

    # --- serverless (Vercel) mode ------------------------------------------------
    # No background process: the timetable is computed from the clock and the
    # catalog file, and video ranges are streamed straight from Telegram.
    # Turned on automatically on Vercel (which sets VERCEL=1).
    serverless: bool = False
    catalog_file: Path = PROJECT_ROOT / "config" / "catalog.json"
    # Largest byte range one video response streams (the browser asks for the rest).
    serverless_range_mb: int = Field(8, ge=1, le=64)

    # --- temporary storage ---------------------------------------------------
    workspace_dir: Path = Path(tempfile.gettempdir()) / "retro-kids-tv"
    max_file_size_mb: int = Field(500, ge=1, le=20_000)
    max_workspace_mb: int = Field(2_000, ge=1)
    min_free_disk_mb: int = Field(500, ge=0)
    delete_grace_seconds: float = Field(15.0, ge=0)

    # --- downloads -------------------------------------------------------------
    max_concurrent_downloads: int = Field(1, ge=1, le=4)
    download_timeout_seconds: float = Field(600.0, gt=0)
    download_retries: int = Field(2, ge=0, le=10)
    retry_backoff_seconds: float = Field(3.0, ge=0)
    catalog_timeout_seconds: float = Field(30.0, gt=0)

    # --- channel ----------------------------------------------------------------
    prefetch_lead_seconds: float = Field(900.0, ge=0)
    tick_interval_seconds: float = Field(1.0, gt=0)
    schedule_lookahead: int = Field(6, ge=2, le=50)
    # series_order: series in ascending catalog number, one random episode each, then wrap.
    # shuffle: rotate shows randomly, each show's episodes in order (previous behavior).
    rotation: str = Field("series_order", pattern=r"^(series_order|shuffle)$")
    failure_cooldown_seconds: float = Field(600.0, ge=0)
    max_consecutive_failures: int = Field(5, ge=1)
    off_air_retry_seconds: float = Field(60.0, gt=0)
    random_seed: int | None = None

    # --- serving -------------------------------------------------------------------
    max_range_chunk_mb: int = Field(8, ge=1, le=256)
    max_readers_per_media: int = Field(64, ge=1)

    # --- telegram provider (RKTV_PROVIDER=telegram) ----------------------------------
    # Credentials come from .env only. api_id/api_hash: https://my.telegram.org
    telegram_api_id: int | None = None
    telegram_api_hash: SecretStr = SecretStr("")
    telegram_session: Path = PROJECT_ROOT / ".telegram" / "rktv.session"  # git-ignored
    # For cloud hosting: the same login as a secret string (python -m scripts.telegram_export_session).
    # When set, it is used instead of the session file.
    telegram_session_string: SecretStr = SecretStr("")
    # Telegram gateway (see app/gateway.py). Telegram ends a login that is used
    # from two network addresses at once (AuthKeyDuplicatedError), and every
    # Vercel instance has its own address. So on Vercel, Telegram is reached
    # only through one gateway process that owns the login.
    telegram_gateway_url: str = Field("", pattern=r"^(|https?://[^\s]+)$")
    telegram_gateway_token: SecretStr = SecretStr("")  # shared secret, at least 32 characters
    # Let serverless instances use a Telegram login directly. Unsafe with more
    # than one instance; for single-instance hosts and tests only.
    telegram_direct_on_serverless: bool = False
    gateway_port: int = Field(8787, ge=1, le=65535)
    # Downloads from Telegram at once; more requests wait up to gateway_queue_seconds.
    gateway_max_concurrent: int = Field(24, ge=1, le=128)
    gateway_queue_seconds: float = Field(15.0, gt=0, le=120)
    gateway_cache_mb: int = Field(256, ge=0, le=4096)  # recently read video blocks kept in memory
    gateway_telegram_parallel: int = Field(6, ge=1, le=32)  # block downloads from Telegram at once
    gateway_response_mb: int = Field(16, ge=1, le=64)  # largest piece per browser request
    # Browsers fetch the video straight from the gateway (signed links), not through Vercel.
    gateway_direct_media: bool = True
    site_origin: str = Field("https://kids-of-the-future-gold.vercel.app", pattern=r"^https?://[^/\s]+$")
    telegram_bot: str = Field("", pattern=r"^(|@?[A-Za-z][A-Za-z0-9_]{2,63}|-?\d{1,20})$")
    telegram_catalog_command: str = Field("/normal", pattern=r"^/[A-Za-z0-9_]{1,64}$")
    telegram_command_interval_seconds: float = Field(3.0, ge=0)  # pacing between bot commands
    telegram_poll_seconds: float = Field(1.0, gt=0)
    telegram_quiet_seconds: float = Field(4.0, gt=0)  # reply is complete after this much silence
    telegram_response_timeout_seconds: float = Field(45.0, gt=0)
    telegram_max_pages: int = Field(30, ge=1, le=500)
    telegram_flood_wait_max_seconds: float = Field(120.0, ge=0)
    # Planning estimate for videos sent without duration metadata (replaced by
    # the real duration after download). Median of the series' known durations
    # is used when available.
    telegram_default_duration_minutes: float = Field(25.0, gt=0, le=360)
    telegram_remux: bool = True  # make files browser-ready (faststart / transcode when needed)
    telegram_transcode: bool = True  # allow re-encoding to H.264/AAC if the codec isn't browser-safe
    discovery_timeout_seconds: float = Field(300.0, gt=0)

    # --- video on demand (see config/vod.json) -----------------------------------------
    vod_enabled: bool = True
    vod_config: Path = PROJECT_ROOT / "config" / "vod.json"
    # Browser-ready MP4 copies of episodes whose original isn't MP4 (scripts.convert_media)
    converted_dir: Path = PROJECT_ROOT / "data" / "converted"  # git-ignored
    convert_threads: int = Field(2, ge=1, le=32)  # CPU threads for one ffmpeg job
    # x264 speed/size trade-off; quality is set by CRF 18 either way (faster = bigger files, same look)
    convert_preset: str = Field("medium", pattern=r"^(ultrafast|superfast|veryfast|faster|fast|medium|slow|slower)$")
    convert_max_gb: float = Field(80, gt=0)  # stop converting when the copies take this much disk
    convert_min_free_gb: float = Field(30, ge=0)  # ... or when the disk has less than this free
    vod_classification: Path = PROJECT_ROOT / "config" / "classification.json"  # VOD vs VOD Young
    vod_db: Path = PROJECT_ROOT / "data" / "vod.sqlite3"  # git-ignored
    # Signs playback links. Empty = a random secret kept in the VOD database.
    vod_secret: SecretStr = SecretStr("")
    vod_link_ttl_minutes: float = Field(360, gt=0, le=7 * 24 * 60)

    # --- admin ---------------------------------------------------------------------
    # Empty token = POST /api/channel/restart is disabled.
    admin_token: SecretStr = SecretStr("")

    @property
    def media_dir(self) -> Path:
        return self.workspace_dir / "media"

    @property
    def state_file(self) -> Path:
        return self.workspace_dir / "channel_state.json"

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_workspace_bytes(self) -> int:
        return self.max_workspace_mb * 1024 * 1024


def load_settings(**overrides) -> Settings:
    """Build settings from defaults, ``.env``, environment and explicit overrides."""
    if load_dotenv is not None:
        load_dotenv(PROJECT_ROOT / ".env", override=False)
    values: dict = {}
    for name in Settings.model_fields:
        raw = os.environ.get(ENV_PREFIX + name.upper())
        if raw is not None and raw != "":
            values[name] = raw
    if "serverless" not in values and os.environ.get("VERCEL"):
        values["serverless"] = True
    values.update(overrides)
    if values.get("serverless") in (True, "1", "true", "True") and "vod_db" not in values:
        # Vercel: only the temp folder is writable, and it lasts as long as one instance.
        values["vod_db"] = Path(tempfile.gettempdir()) / "rktv-vod.sqlite3"
    return Settings(**values)
