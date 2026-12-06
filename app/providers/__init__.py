from __future__ import annotations

from app.config import Settings
from app.providers.base import ContentProvider, EpisodeUnavailable, ProviderError


def build_provider(settings: Settings) -> ContentProvider:
    if settings.provider == "demo":
        from app.providers.demo_provider import DemoProvider

        return DemoProvider(settings.shows_config, settings.ffmpeg_path)
    if settings.provider == "http":
        from app.providers.http_provider import AuthorizedHttpProvider

        return AuthorizedHttpProvider(settings.authorized_sources)
    if settings.provider == "telegram":
        from app.providers.telegram_provider import TelegramProvider

        return TelegramProvider(settings)
    raise ValueError(f"Unknown provider {settings.provider!r}")


__all__ = ["ContentProvider", "EpisodeUnavailable", "ProviderError", "build_provider"]
