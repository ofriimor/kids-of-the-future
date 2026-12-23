"""One-time Telegram login for Kids of the Future.

    python -m scripts.telegram_login

Asks for your phone number, the login code Telegram sends you, and your
two-step verification password if you have one. Creates the session file at
RKTV_TELEGRAM_SESSION (default .telegram/rktv.session, git-ignored).

Treat the session file like a password: it gives full access to your account.
To log out everywhere: Telegram > Settings > Devices > terminate the session,
then delete the file.
"""

from __future__ import annotations

import asyncio
import sys

from app.config import load_settings


async def main() -> int:
    s = load_settings()
    if not s.telegram_api_id or not s.telegram_api_hash.get_secret_value():
        print("Missing RKTV_TELEGRAM_API_ID / RKTV_TELEGRAM_API_HASH in .env (get them at https://my.telegram.org).")
        return 1
    from telethon import TelegramClient

    s.telegram_session.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(s.telegram_session), s.telegram_api_id, s.telegram_api_hash.get_secret_value())
    await client.start()  # interactive: phone, code, 2FA password
    me = await client.get_me()
    print(f"Logged in as {me.first_name or 'your account'}. Session saved to {s.telegram_session}")
    if s.telegram_bot:
        target = s.telegram_bot
        entity = int(target) if target.lstrip("-").isdigit() else target.lstrip("@")
        try:
            bot = await client.get_entity(entity)
            print(f"Bot found: {getattr(bot, 'first_name', None) or getattr(bot, 'username', target)}")
        except Exception as exc:  # noqa: BLE001
            print(f"Could not find the bot '{target}': {type(exc).__name__}. Check RKTV_TELEGRAM_BOT.")
    await client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
