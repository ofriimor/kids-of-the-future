"""VOD provider registry: ``config/vod.json`` names a provider by its ``type``."""

from __future__ import annotations

from app.vod.config import ProviderConfig
from app.vod.providers.base import ProviderContext, VodProvider


def _registry() -> dict[str, type[VodProvider]]:
    from app.vod.providers.channel_catalog import ChannelCatalogProvider
    from app.vod.providers.local_folder import LocalFolderProvider
    from app.vod.providers.mock import MockProvider
    from app.vod.providers.telegram_channel import TelegramChannelProvider

    return {p.type: p for p in (MockProvider, LocalFolderProvider, TelegramChannelProvider, ChannelCatalogProvider)}


def build_vod_provider(config: ProviderConfig, ctx: ProviderContext) -> VodProvider:
    registry = _registry()
    if config.type not in registry:
        raise ValueError(f"Unknown VOD provider type {config.type!r} (known: {', '.join(sorted(registry))})")
    return registry[config.type](config, ctx)
