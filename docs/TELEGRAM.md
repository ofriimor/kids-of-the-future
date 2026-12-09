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

## Episodes that aren't MP4

Some of the bot's videos are AVI, FLV, MKV or WebM, which browsers don't play.
On the gateway computer (FFmpeg installed, gateway running):

```
python -m scripts.convert_media probe     # what each file contains and what would be done
python -m scripts.convert_media run       # make the copies (one at a time, low priority)
python -m scripts.convert_media status
```

H.264/AAC inside another container is only remuxed (no quality loss, about a
second per episode); other codecs are re-encoded to H.264 (CRF 18) / AAC.
Each copy is checked with ffprobe, saved in `data/converted/`, and served by
the gateway from disk; the episode keeps its id. `run` updates
`config/catalog.json`: commit and push it. Settings: `RKTV_CONVERT_THREADS`
(2), `RKTV_CONVERT_MAX_GB` (80), `RKTV_CONVERT_MIN_FREE_GB` (30). Downloads
pause while 6 or more viewers are watching. The copies exist only on the
gateway computer: moving the gateway means copying `data/converted/` too.

## Season and episode numbers

The bot's captions rarely give numbers, so `python -m scripts.fix_episode_numbers`
reads each video's file name ("hahamama.S2E8", "ע1 פ47+48") through the gateway
and corrects the catalog, series by series, only where the names give every
episode a distinct number. `build_catalog` does the same for new series.
