"""Your Telegram login as a session string, for cloud hosting.

    python -m scripts.telegram_export_session          # print the local login
    python -m scripts.telegram_export_session --new    # a separate login, saved to a file

Use --new for Vercel. It logs in again (phone, code) as a separate device,
so the website and this computer never share one login: Telegram ends a
login that is used from two places at once (AuthKeyDuplicatedError). The
string is written to .telegram/vercel-session.txt (git-ignored) and opened in
Notepad, so it never appears in the terminal.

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


async def new_login(s) -> int:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(StringSession(), s.telegram_api_id, s.telegram_api_hash.get_secret_value(),
                            device_model="Kids of the Future (Vercel)")
    await client.start()  # interactive: phone, code, 2FA password
    try:
        value = client.session.save()
    finally:
        await client.disconnect()
    out = s.telegram_session.parent / "vercel-session.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(value + chr(10), encoding="utf-8")
    print(f"Saved the new login to {out} (keep it secret).")
    print("Paste it in Vercel > Settings > Environment Variables as RKTV_TELEGRAM_SESSION_STRING, then redeploy.")
    if sys.platform == "win32":
        import subprocess
        subprocess.Popen(["notepad.exe", str(out)])
    return 0


async def main() -> int:
    s = load_settings()
    if not s.telegram_api_id or not s.telegram_api_hash.get_secret_value():
        print("Missing RKTV_TELEGRAM_API_ID / RKTV_TELEGRAM_API_HASH in .env.")
        return 1
    if "--new" in sys.argv[1:]:
        return await new_login(s)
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
