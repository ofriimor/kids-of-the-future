"""``config/vod.json``: which providers feed the VOD library, and what they may show.

Every provider has an **allowlist**: only shows whose external id or title
matches one of the ``allow`` patterns (shell-style, ``*`` = everything) and
none of the ``deny`` patterns are ingested. An empty ``allow`` lets nothing in,
so a new provider shows no content until you list what you're authorized to use.
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

PROVIDER_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"


class ProviderConfig(BaseModel):
    id: str = Field(pattern=PROVIDER_ID_PATTERN)
    type: str = Field(pattern=r"^[a-z_]{1,32}$")
    enabled: bool = True
    title: str = ""
    # Who authorized this content / under which license. Shown in the admin page.
    license: str = ""
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    # Pacing and reliability
    min_sync_interval_seconds: float = Field(300, ge=0)
    discover_timeout_seconds: float = Field(600, gt=0)
    retries: int = Field(2, ge=0, le=10)
    retry_backoff_seconds: float = Field(5, ge=0)
    options: dict[str, Any] = Field(default_factory=dict)

    def allows(self, external_id: str, title: str) -> bool:
        def match(patterns: list[str]) -> bool:
            names = (external_id.casefold(), title.casefold())
            return any(fnmatch.fnmatchcase(n, p.casefold()) for p in patterns for n in names)

        return match(self.allow) and not match(self.deny)


class SponsorConfig(BaseModel):
    """The site's own sponsor screen, shown while an episode is being prepared.

    It is this site's ad, not a source's: it never stands in for a step the
    source requires (those are access steps the viewer completes themselves).
    """
    enabled: bool = False
    title: str = "החסות שלנו"
    text: str = ""
    image_url: str = ""  # same-site path (/static/...) or https URL
    link_url: str = ""   # optional "more info" link, https only
    link_label: str = "למידע נוסף"
    min_seconds: float = Field(0, ge=0, le=60)  # show it at least this long, even if the episode is ready sooner


class VodConfig(BaseModel):
    enabled: bool = True
    sync_interval_minutes: float = Field(30, gt=0)
    sponsor: SponsorConfig = Field(default_factory=SponsorConfig)
    retrieval_timeout_seconds: float = Field(180, gt=0, le=1800)
    providers: list[ProviderConfig] = Field(default_factory=list)


class VodConfigError(Exception):
    pass


def load_vod_config(path: Path) -> VodConfig | None:
    """The config, or None if the file doesn't exist."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        cfg = VodConfig.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise VodConfigError(f"Invalid {path.name}: {exc}") from exc
    ids = [p.id for p in cfg.providers]
    if len(ids) != len(set(ids)):
        raise VodConfigError(f"Invalid {path.name}: provider ids must be unique")
    return cfg
