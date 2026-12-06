# Telegram provider

Streams episodes from a Telegram bot through your own Telegram account.
Use it only for content you are authorized to retrieve and stream.

## How it works

```
your account (Telethon, user session)
   │  /normal  ─────────────▶ bot ──▶ numbered series list (+ /normal__pageN)
   │  /33      ─────────────▶ bot ──▶ video messages (+ /33__page2 ...)
   │  re-fetch 1 message ───▶ download ONE episode to the temp workspace
   ▼
FFmpeg: faststart remux (or transcode if the codec isn't browser-safe)
   ▼
VideoManager: verify → atomic rename → serve with HTTP Range → delete after airing
```

* **User account, not a bot token.** The Bot API cannot talk to another bot,
  so the provider uses the client API with your account via Telethon.
* **Catalog**: `/normal` replies are collected until the bot is quiet for
  `RKTV_TELEGRAM_QUIET_SECONDS`; numbered lines become series, numbers keep
  their gaps (e.g. no 54). Catalog pagination (`/normal__page2`) is followed.
* **Discovery**: when the server starts, the series list is loaded, then each
  series is asked for its episodes **one at a time, in broadcast order**,
  following `/N__pageK` links up to `RKTV_TELEGRAM_MAX_PAGES` (pages already
  visited are never requested again). Only message metadata is read: nothing
  is downloaded during discovery. The channel starts as soon as the first
  series is known, and waits at a series still being discovered rather than
  skipping it. A series that returns no usable episode is skipped.
* **Episode identity**: episodes are identified by Telegram's document id, which
  stays the same when the bot re-sends the same file. That keeps the "recently
  played" memory and the saved timeline valid across restarts, even though the
  bot's messages get new ids each time.
* **Duration** comes from the video's Telegram metadata when present. If the
  bot sends videos without it, the episode is planned with an estimate (the
  median of the series' known durations, else
  `RKTV_TELEGRAM_DEFAULT_DURATION_MINUTES`). When the file is downloaded, its
  real length is read from the MP4 index (no extra download) and the schedule
  is corrected before the episode airs. The guide marks start times that are
  still estimates with "~". Measured durations are remembered across restarts.
* **Download**: right before downloading, the one chosen message is fetched
  again (fresh file reference). If it has disappeared, the series is asked for
  again and the same file is looked up by document id; then it's retried once.
* **Pacing and limits**: one command at a time (no interleaved replies), at
  least `RKTV_TELEGRAM_COMMAND_INTERVAL_SECONDS` between commands, Telegram
  flood waits up to `RKTV_TELEGRAM_FLOOD_WAIT_MAX_SECONDS` are honored, longer
  ones fail the operation (the VideoManager retries with a bound; the
  scheduler then skips and cools the episode down).
* **Browser compatibility**: H.264 video is stream-copied with `+faststart`
  (seconds, lossless), so viewers joining mid-episode can seek immediately.
  Other codecs are re-encoded to H.264/AAC when `RKTV_TELEGRAM_TRANSCODE=true`.

## Setup (Windows)

1. Create API credentials at https://my.telegram.org → *API development tools*.
2. Copy `.env.example` to `.env` and fill in `RKTV_TELEGRAM_API_ID`,
   `RKTV_TELEGRAM_API_HASH` and `RKTV_TELEGRAM_BOT`.
3. Install dependencies (adds Telethon): `pip install -r requirements.txt`
4. Log in once (phone number, code, 2FA password if set):
   ```powershell
   python -m scripts.telegram_login
   ```
5. Test the bot connection and parsing:
   ```powershell
   python -m scripts.telegram_probe 33
   python -m scripts.telegram_probe 33 --download
   ```
6. Set `RKTV_PROVIDER=telegram` in `.env` and start the server as usual.

The session file (`.telegram/rktv.session`) is a credential: it's git-ignored,
never logged, and never sent to the browser. Telethon stores it as a small
SQLite file; it holds only login data, not catalog or video data.

## When the probe output looks wrong

The parser was written from the description of the bot's behavior, not from
its real replies, so the first run may need a tweak. The probe saves the raw
replies to `.telegram/probe-output.txt`. Typical cases:

| Probe shows | Likely cause | Where to adjust |
|---|---|---|
| 0 series found | catalog lines have another shape | `parse_catalog` in `app/providers/telegram_parsing.py` |
| Pages read stops at 1 | pagination command written differently | `PAGE_COMMAND_RE` |
| Videos: 0, "buttons but no video" listed | the bot sends files only after a button press | needs a button step in `TelegramProvider.list_episodes` |
| Wrong season/episode numbers | captions use another pattern | `SEASON_RES` / `EPISODE_RES` |

Send the probe's console output (and, if useful, the relevant lines of
`probe-output.txt`) to get the parser adjusted.

## Limitations

* The full series list is re-discovered after every server restart (state is
  kept in memory, no database). With ~40 series at the default pacing this
  takes a few minutes, but broadcasting starts after the first series.
* The current episode must be downloaded before it can air. Prefetching starts
  `RKTV_PREFETCH_LEAD_SECONDS` before the current episode ends, which covers
  normal downloads; a very slow download makes the next episode start late
  (standby screen), never early.
* Single server process only.
