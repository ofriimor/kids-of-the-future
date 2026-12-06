"""Print your Telegram login as a session string, for cloud hosting.

    python -m scripts.telegram_export_session

Paste the printed string into your host's secret variables as
RKTV_TELEGRAM_SESSION_STRING (e.g. Railway > Variables). Never put it in a
file in the repository, in chat, or anywhere public: it gives full access to
your Telegram account, like a logged-in device.

To revoke it: Telegram > Settings > Devices > terminate that session.
"""

from __future__ import annotations

import asyncio
import sys

from app.config import load_settings


async def main() -> int:
    s = load_settings()
    if not s.telegram_api_id or not s.telegram_api_hash.get_secret_value():
        print("Missing RKTV_TELEGRAM_API_ID / RKTV_TELEGRAM_API_HASH in .env.")
        return 1
    if not s.telegram_session.exists():
        print("No session file yet. Run: python -m scripts.telegram_login")
        return 1
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(str(s.telegram_session), s.telegram_api_id, s.telegram_api_hash.get_secret_value())
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("The session file is no longer logged in. Run: python -m scripts.telegram_login")
            return 1
        value = StringSession.save(client.session)
    finally:
        await client.disconnect()
    print("\nYour session string (keep it secret, copy it as one line):\n")
    print(value)
    print("\nSet it as the secret variable RKTV_TELEGRAM_SESSION_STRING on your host.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
