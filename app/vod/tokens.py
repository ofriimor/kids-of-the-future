"""Short-lived signed playback links.

A link is ``/api/vod/media/<token>`` where the token carries the episode id,
an expiry time and the current "epoch", signed with HMAC-SHA256. The admin
"revoke all links" action bumps the epoch, which invalidates every link handed
out so far. No database lookup is needed to check a token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class TokenSigner:
    def __init__(self, secret: bytes) -> None:
        if len(secret) < 16:
            raise ValueError("token secret must be at least 16 bytes")
        self._secret = secret

    def _sig(self, payload: bytes) -> bytes:
        return hmac.new(self._secret, payload, hashlib.sha256).digest()[:20]

    def sign(self, episode_id: str, expires_at: float, epoch: int) -> str:
        payload = f"{episode_id}|{int(expires_at)}|{epoch}".encode("utf-8")
        return f"{_b64(payload)}.{_b64(self._sig(payload))}"

    def verify(self, token: str, now: float, epoch: int) -> str | None:
        """The episode id, or None if the token is forged, expired or revoked."""
        try:
            p64, s64 = token.split(".", 1)
            payload, sig = _unb64(p64), _unb64(s64)
        except (ValueError, TypeError):
            return None
        if not hmac.compare_digest(sig, self._sig(payload)):
            return None
        try:
            episode_id, exp, tok_epoch = payload.decode("utf-8").rsplit("|", 2)
            if int(exp) <= now or int(tok_epoch) != epoch:
                return None
        except ValueError:
            return None
        return episode_id

    # Generic signed values, for state that has to survive without a database
    # (serverless mode): the server can trust what it signed earlier.
    def seal(self, kind: str, *fields: str | float) -> str:
        payload = "|".join([kind, *(str(int(f)) if isinstance(f, float) else str(f) for f in fields)]).encode("utf-8")
        return f"{_b64(payload)}.{_b64(self._sig(payload))}"

    def unseal(self, token: str, kind: str, count: int) -> list[str] | None:
        """The fields of a value sealed with ``seal(kind, ...)``, or None if forged."""
        try:
            p64, s64 = token.split(".", 1)
            payload, sig = _unb64(p64), _unb64(s64)
            if not hmac.compare_digest(sig, self._sig(payload)):
                return None
            parts = payload.decode("utf-8").split("|")
        except (ValueError, TypeError, UnicodeDecodeError):
            return None
        if len(parts) < count + 1 or parts[0] != kind:
            return None
        # The first field may itself contain "|" (episode ids don't, but be safe): join the head.
        head = "|".join(parts[1:len(parts) - count + 1])
        return [head, *parts[len(parts) - count + 1:]]
