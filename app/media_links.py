"""Signed, short-lived video links that point straight at the Telegram gateway.

The website (Vercel) decides who may watch what; the browser then fetches the
video bytes directly from the gateway, so video traffic never passes through
Vercel. A link names exactly one episode (its Telegram message and document)
and expires; the gateway accepts only links signed with a key derived from the
shared gateway secret, so a link can't be forged or changed to another file.

Link: ``{gateway}/m/{payload}.{signature}`` (URL-safe base64, no query string,
so the token never ends up in a Referer header: the site also sends
``Referrer-Policy: no-referrer``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from dataclasses import dataclass

from app.catalog import CatalogEpisode
from app.config import Settings

VERSION = "m1"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def media_key(gateway_token: str) -> bytes:
    """A separate key for links: the gateway secret itself is never put in a URL."""
    return hmac.new(gateway_token.encode(), b"rktv-media-link-v1", hashlib.sha256).digest()


@dataclass(frozen=True)
class MediaClaim:
    episode_id: str
    show_id: str
    message_id: int
    doc_id: int
    size: int
    expires: int

    def episode(self) -> CatalogEpisode:
        return CatalogEpisode(id=self.episode_id, show_id=self.show_id, season=1, episode=1, duration_seconds=1,
                              message_id=self.message_id, doc_id=self.doc_id, size=self.size, mime_type="video/mp4")


def sign(key: bytes, ep: CatalogEpisode, expires: float) -> str:
    payload = "|".join([VERSION, ep.id, ep.show_id, str(ep.message_id), str(ep.doc_id), str(ep.size),
                        str(int(expires))]).encode()
    return f"{_b64(payload)}.{_b64(hmac.new(key, payload, hashlib.sha256).digest()[:24])}"


def verify(key: bytes, token: str, now: float) -> MediaClaim | None:
    """The claim, or None if the link is forged, malformed or expired."""
    try:
        p64, s64 = token.split(".", 1)
        payload, sig = _unb64(p64), _unb64(s64)
    except (ValueError, TypeError):
        return None
    if len(payload) > 512 or not hmac.compare_digest(sig, hmac.new(key, payload, hashlib.sha256).digest()[:24]):
        return None
    try:
        version, eid, show_id, mid, did, size, exp = payload.decode().split("|")
        claim = MediaClaim(eid, show_id, int(mid), int(did), int(size), int(exp))
    except (ValueError, UnicodeDecodeError):
        return None
    if version != VERSION or claim.expires <= now or claim.size <= 0 or claim.message_id <= 0:
        return None
    return claim


def direct_url(settings: Settings, ep: CatalogEpisode, expires: float) -> str | None:
    """A link straight to the gateway, or None when the site serves the video itself."""
    base = settings.telegram_gateway_url.rstrip("/")
    token = settings.telegram_gateway_token.get_secret_value()
    if not (settings.gateway_direct_media and base and len(token) >= 32):
        return None
    return f"{base}/m/{sign(media_key(token), ep, expires)}"


def gateway_origin(settings: Settings) -> str | None:
    """``https://host[:port]`` of the gateway, for the page's Content-Security-Policy."""
    from urllib.parse import urlsplit

    if not (settings.gateway_direct_media and settings.telegram_gateway_url):
        return None
    parts = urlsplit(settings.telegram_gateway_url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("https", "http") and parts.netloc else None
