# Retro Kids TV 📺

A private, 24/7 nostalgic TV channel that runs on your own computer. Episodes
play back to back on a server-controlled clock, every viewer joins the same
live position, the next episode is prepared in the background, and every video
file is temporary: it is deleted automatically once it has been broadcast.

It ships with a **DemoProvider** that renders original sample episodes locally
(no third-party media), so everything works out of the box, plus an HTTPS
provider and a **Telegram provider** for content you are authorized to stream.

---

## Quick start (Windows + VS Code)

Requirements: **Python 3.11 or newer** ([python.org](https://www.python.org/downloads/), tick "Add python.exe to PATH") and VS Code with the Python extension.

Open the project folder in VS Code, then open a terminal (`` Ctrl+` ``):

```powershell
# 1. Create and activate a virtual environment
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
#   If PowerShell blocks the script, run once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
#   (or use Command Prompt: .venv\Scripts\activate.bat)

# 2. Install dependencies (includes a bundled FFmpeg for the demo videos)
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Run the tests
pytest

# 4. Start the channel
python -m uvicorn app.main:app --reload
```

Open **http://localhost:8000**. The first episode is rendered in a few
seconds ("מיד מתחילים…"), then the broadcast starts. Episodes in the demo are
40 to 90 seconds long so you can watch transitions happen.

In VS Code you can also press **F5** and choose *"Retro Kids TV (uvicorn
--reload)"*; the test explorer is preconfigured for pytest.

> Tip: `python -m uvicorn app.main:app --reload --timeout-graceful-shutdown 5` makes
> Ctrl+C / reloads finish quickly even while a browser is connected.

### Try the "live" behavior

1. Open http://localhost:8000 and wait 20 seconds.
2. Open the same address in a second browser window (or on your phone if you
   deliberately expose it, see Security). It joins at the same moment, it
   does not restart the episode.
3. Watch an episode end: static, a "now showing" bumper, and the next episode.

---

## How it works

```
             ┌──────────────── ChannelService (1 tick/second) ─────────────────┐
             │                                                                  │
 config ──▶ Provider ──▶ Scheduler ──▶ VideoManager ──▶ temp workspace (.part → .mp4)
 (shows)   (demo/http)   timeline     downloads, states,        │
                         clock        readers, deletion         ▼
                                                     GET /api/media/{opaque id}
                                                     (HTTP Range, 206 Partial Content)
 Browser ── polls /api/channel/live every ~4 s, keeps <video> at serverNow − slot.start
```

| File | Role |
|---|---|
| `app/main.py` | FastAPI app, routes, security headers, lifespan (startup/shutdown); picks serverless mode on Vercel |
| `app/serverless.py`, `app/timetable.py`, `app/telegram_stream.py`, `app/catalog.py` | Vercel mode: clock-based timetable, Telegram range streaming, the catalog file |
| `app/channel.py` | The broadcast loop: advances the timeline, starts downloads and prefetches, skips failures, persists state |
| `app/scheduler.py` | Pure scheduling logic: picks episodes, keeps a contiguous timeline, cooldowns for failed episodes |
| `app/video_manager.py` | Temporary-file lifecycle: `QUEUED → DOWNLOADING → READY → PLAYING → FINISHED → DELETING → DELETED` (or `FAILED`) |
| `app/media_response.py` | Range-aware streaming response that knows when the client is really done |
| `app/cleanup.py` | Workspace safety marker, Windows-tolerant deletion, stale-file cleanup |
| `app/providers/` | `base.py` interface, `demo_provider.py`, `http_provider.py`, `telegram_provider.py` + `telegram_parsing.py`, `ffmpeg_util.py` |
| `scripts/` | `telegram_login.py` (one-time login), `telegram_probe.py` (test the bot connection), `build_catalog.py` (catalog for Vercel), `telegram_export_session.py` (login string for Vercel) |
| `static/` | Hebrew RTL frontend (HTML, CSS, vanilla JS) |
| `config/shows.json` | Demo catalog (show names, patterns, durations) |

### A real live channel (not a "plays while watched" playlist)

The channel is **server-authoritative and advances with the wall clock while
the server process is running**, whether or not anyone is watching. Each slot
has a start time on the server clock; a viewer who opens the page at 18:12
for a slot that started at 18:00 begins at minute 12. The browser estimates
the server/browser clock difference and corrects drift larger than 3.5 s.

What it does **not** do: broadcast while the backend is stopped. When the
server starts again it reads a small timeline file (`channel_state.json` in
the temp workspace) and continues on the same timetable:

* restarted before the current episode ended (e.g. `--reload` after a code
  change) → resumes mid-episode on the original clock. The file is fetched
  again, so viewers see a short standby screen first;
* restarted after part of the saved timeline elapsed → continues with the
  slot scheduled for *now* (the skipped episodes were simply never shown);
* restarted after the whole saved timeline elapsed → starts a fresh episode now.

This is also how Uvicorn's `--reload` is handled: the reloader starts a new
process that loses in-memory state, but the timeline file survives in the
temp folder. Run a **single** server process; multiple workers would each run
their own channel.

When an episode is not ready yet (first start, slow download), the channel
shows standby and its clock is held until the file is ready, so nobody misses
the beginning. Once an episode is on air its clock never stops.

### Programming: series order, random episode

By default (`RKTV_ROTATION=series_order`) the channel works like this:

1. Series air in ascending order of their catalog `number` (the demo uses
   17, 18, 19, 21: gaps such as a missing 20 are fine).
2. For each series, **one random episode** is chosen. A series doesn't repeat
   an episode until all of its episodes have had a turn.
3. After the highest number, the rotation wraps back to the lowest.
4. A series with no available episode is skipped (logged), and the rotation
   moves on to the next number.

The rotation position and the "recently played" memory are saved in the
timeline file, so a restart continues with the next series instead of
starting over. `RKTV_ROTATION=shuffle` restores the older mode: random series
order, each series airing its episodes in sequence.

To set the order for your own content, give each show a `number` in
`config/shows.json` (demo) or `config/authorized_sources.json` (HTTP provider).

The page shows **עכשיו בשידור** and **מיד אחר כך** under the TV, and the
guide lists start times and episode lengths taken from the real schedule. A failed episode gets a
10-minute cooldown and is skipped; after 5 consecutive failures the channel
goes off-air for a minute instead of retrying in a loop. An empty or
unreachable catalog shows an off-air screen and is retried every minute.

---

## Temporary storage and cleanup

* Workspace: `%TEMP%\retro-kids-tv` by default (`RKTV_WORKSPACE_DIR` to change).
  It contains a marker file; the app **refuses to use a non-empty folder
  without that marker**, so it can never delete your own videos.
* At most **two** episodes exist at once: the current one and the prefetched
  next one (prefetch starts `RKTV_PREFETCH_LEAD_SECONDS` before the current
  episode ends).
* Downloads are written to `<random id>.part` and only renamed to
  `<random id>.mp4` (atomic `os.replace`) after verification: non-empty, under
  the size limit, valid MP4 signature. Partial files are never served.
* Limits: per-file size, total workspace size, minimum free disk space,
  download timeout, number of retries, number of concurrent downloads.
* **When is a file deleted?** When its slot has ended, a grace period has
  passed (`RKTV_DELETE_GRACE_SECONDS`, for viewers a few seconds behind), and
  no HTTP response is still reading it. Reader counting is tied to the
  completion of the actual HTTP response, not to the route handler returning.
  Video responses are served in chunks of at most 8 MB, so connections are
  short-lived and nothing pins a file for long.
* Prefetches that are no longer needed (schedule changed) are cancelled and
  their partial files removed.
* **Windows file locking**: a file that is still open (by a response, an
  antivirus scan, an FFmpeg process that is shutting down) cannot be deleted.
  The app keeps it in `FINISHED` and retries every second; leftover files that
  no entry owns are swept as orphans.
* **Shutdown** (Ctrl+C, reload): downloads are cancelled and the media folder
  is emptied. An `atexit` hook tries once more.
* **Startup**: any `.mp4` / `.part` left from a previous run is deleted.

**Limits of guaranteed deletion.** If the process is killed hard (Task
Manager "End task", power loss, blue screen) no cleanup code can run, and at
most two temporary files (plus one partial) stay in `%TEMP%\retro-kids-tv\media`
until the next start of the app, which removes them. If you stop using the
app, delete that folder manually. Windows' own temp cleanup (Storage Sense) may
also remove it eventually. Deleting a file also does not securely erase it
from the disk.

---

## API

| Method & path | Description |
|---|---|
| `GET /health` | Status, provider, channel state, media state counts, workspace size |
| `GET /api/channel/live` | `status` (`on_air` / `standby` / `off_air`), `server_time`, current slot with live `offset_seconds` and media URL, next slot |
| `GET /api/channel/schedule` | Current + upcoming slots with start times |
| `GET /api/channel/next` | The next slot and its prefetch state |
| `GET /api/shows` | Shows with episode counts |
| `GET`/`HEAD /api/media/{media_id}` | The video. Supports `Range` (206, 416), opaque ids only |
| `POST /api/channel/restart` | Rebuilds the schedule. **Disabled** unless `RKTV_ADMIN_TOKEN` is set; then requires header `X-Admin-Token` |

Errors are JSON: `{"error": "not_found", "detail": "..."}`. Interactive docs:
http://localhost:8000/docs.

---

## Adding an authorized content provider

### Option A: HTTPS files you have rights to (built in)

For content you own or are licensed to use (your own hosting, a licensed
service, public-domain or Creative Commons files whose license allows it):

1. Copy `config/authorized_sources.example.json` to
   `config/authorized_sources.json` (git-ignored).
2. List `allowed_hosts`, and for each episode its `url` (HTTPS only),
   `duration_seconds`, and a `license` note saying who authorized it.
3. Files must be browser-friendly MP4 (H.264 video, AAC audio, ideally
   encoded with `-movflags +faststart`).
4. Set `RKTV_PROVIDER=http` in `.env` and restart.

Redirects to hosts outside `allowed_hosts` are rejected; URLs are never logged.

### Option B: write your own provider

Subclass `ContentProvider` in `app/providers/` and implement three methods:

```python
class MyProvider(ContentProvider):
    name = "mine"
    async def list_shows(self) -> list[Show]: ...
    async def list_episodes(self, show_id: str) -> list[Episode]: ...  # include duration_seconds
    async def fetch_episode(self, episode_id: str, destination: Path, *, max_bytes: int) -> None:
        ...  # write the MP4 to `destination`; raise EpisodeUnavailable / ProviderError on failure
```

Register it in `app/providers/__init__.py` and add its name to the `provider`
pattern in `app/config.py`. Verification, atomic rename, retries, timeouts,
prefetching, serving and deletion are handled for you.

### Option C: Telegram bot (built in)

Streams episodes from a Telegram bot through your own account (Telethon).
Short version, full guide in **[docs/TELEGRAM.md](docs/TELEGRAM.md)**:

```powershell
# 1. fill in RKTV_TELEGRAM_API_ID / _API_HASH / _BOT in .env (from my.telegram.org)
python -m scripts.telegram_login          # once: phone + code
python -m scripts.telegram_probe 33       # check catalog, episodes, pagination
python -m scripts.telegram_probe 33 --download   # check one real download
# 2. set RKTV_PROVIDER=telegram in .env, then:
python -m uvicorn app.main:app --reload
```

---

## Hosting on Vercel

Vercel runs short functions, not an always-on server, so on Vercel the app
switches to **serverless mode** by itself (Vercel sets `VERCEL=1`):

* **Timetable from the clock.** The episode list is saved once in
  `config/catalog.json`. Every request works out "what is on now" from that
  file and the current time, so every viewer on every server instance sees
  the same episode at the same moment, with nothing running in between.
* **Video straight from Telegram.** `/api/media/<id>` fetches only the
  requested part of the file (up to 8 MB per request, in 512 KB blocks) and
  streams it to the browser. Nothing is stored on the server.
* Same programming as locally: series in catalog-number order, one episode of
  each, every episode of a series before any repeats.

### 1. Build the catalog (on your PC, whenever the bot adds episodes)

Stop the local server first (Ctrl+C): two programs talking to the bot at once
mix up its replies.

```powershell
python -m scripts.build_catalog          # all series (takes a while)
python -m scripts.build_catalog 33 41    # or: only update these series
git add config/catalog.json
git commit -m "Update catalog"
git push                                 # Vercel redeploys by itself
```

Only MP4 episodes are used on Vercel: it can't convert other formats.

### 2. Run the Telegram gateway

Vercel never logs in to Telegram itself. Telegram ends a login that is used
from two network addresses at once (AuthKeyDuplicatedError), and every Vercel
instance has its own address; old and new instances also overlap during a
deploy. So one always-on machine runs the **Telegram gateway**, the only
process that uses the login, and Vercel asks it for the video:

```powershell
python -m scripts.telegram_login       # once, on the gateway machine (phone + code)
python -m app.gateway                  # listens on 127.0.0.1:8787; only one can run per login
tailscale funnel --bg 8787             # a fixed public https address for it (free)
```

Set `RKTV_TELEGRAM_GATEWAY_TOKEN` (32+ random characters) in that machine's
`.env`. `scripts/start-gateway.ps1` starts the gateway and keeps it running
(see the comments inside to start it automatically at sign-in).

### 3. Set the secrets on Vercel

Vercel > your project > **Settings > Environment Variables** (Production):

| Name | Value |
|---|---|
| `RKTV_TELEGRAM_API_ID` | from `.env` |
| `RKTV_TELEGRAM_API_HASH` | from `.env` |
| `RKTV_TELEGRAM_BOT` | from `.env` |
| `RKTV_TELEGRAM_GATEWAY_URL` | the gateway's https address |
| `RKTV_TELEGRAM_GATEWAY_TOKEN` | the same secret as in the gateway's `.env` |

Don't set `RKTV_TELEGRAM_SESSION_STRING` on Vercel. It isn't used there
anymore. Then **Deployments > ... > Redeploy** (environment variables apply to
new deployments only). `/health?telegram=1` shows whether the site can reach
Telegram through the gateway.

### Limits to know

* **The gateway machine must be on.** When it's off or offline, the site shows
  "אין קליטה" until it's back; nothing else breaks.
* **Bandwidth.** Every viewer's video passes through Vercel (roughly 0.5-1 GB
  per viewer per hour). The free Hobby plan includes 100 GB a month.
* **Seeking/buffering.** Each piece comes from Telegram on demand, so the
  first seconds of an episode can take a moment to load.
* **Durations.** The timetable uses the durations the bot reports. Episodes
  without one get an estimate; the screen shows a short intermission if an
  episode ends before its slot.
* The bot sometimes deletes its old messages. The app then asks the bot for
  that series again (slower start for that episode); rebuild the catalog now
  and then to keep it fresh.

## Video on demand ("סדרות לפי בחירה")

Next to the live channel there is an on-demand library: the switch in the
header toggles between **שידור חי** (the default) and **סדרות לפי בחירה**.
Viewers browse series, pick a season and an episode, and watch with
play/pause, ±10 s, a seek bar, resume where they stopped, and auto-next.

The library is provider-agnostic. Sources are listed in `config/vod.json`;
nothing about a particular service is hard-coded:

| type | what it reads | options |
| --- | --- | --- |
| `channel_catalog` | the live channel's own series (`config/catalog.json`), streamed from Telegram like the live channel | `path` |
| `mock` | generated sample series (FFmpeg), with a sample sponsor step and simulated preparation jobs | `interactive_every`, `sponsor_seconds`, `expiring_hours`, `retrieval_seconds`, `retrieval_fail_every`, `shows` |
| `local_folder` | your own video files | `root` (default `media-library`) |
| `telegram_channel` | posts in a Telegram channel **you own or administer** | `channel`, `show_from` (`hashtag`/`caption`), `show_titles`, `max_messages` |

**Your own sponsor screen.** `sponsor` in `config/vod.json` (`enabled`,
`title`, `text`, `image_url`, `link_url`, `min_seconds`) shows the site's own
sponsor card on the TV while an episode is being prepared, then starts the
player by itself. Sources that need time to prepare an episode report their
progress through a job the page polls (`retrieval_timeout_seconds` caps it).
To connect a new source, and for what a source has to support, see
[docs/VOD-INTEGRATION.md](docs/VOD-INTEGRATION.md).

Every provider also has `enabled`, `title`, `license` (who granted the rights;
shown on the admin page), `allow` / `deny` (glob patterns on series ids or
titles; an empty `allow` shows nothing), and sync limits
(`min_sync_interval_seconds`, `retries`, `retry_backoff_seconds`,
`discover_timeout_seconds`).

**Local folder layout:**

```
media-library/
  My Show/
    show.json          {"title": "...", "description": "...", "color": "#ff7a1a"}   (optional)
    poster.jpg         (optional)
    episodes.json      {"Season 1/פרק 1.mp4": {"title": "..."}}                     (optional)
    Season 1/פרק 1.mp4      also: S01E02.mp4, עונה 2/04 - name.mp4, Episode 3.mp4
```

**Telegram channel captions:** `#show_tag עונה 2 פרק 3` (or `S02E03`), with
the episode title on the next line. Only MP4/WebM posts are listed. Uses your
Telegram login from `.env`.

**How access works.** Playback links are signed, expire
(`RKTV_VOD_LINK_TTL_MINUTES`) and can all be revoked at once. If a provider
needs an access step (for example a sponsor message), the viewer must open it
themselves; the server enforces the wait and each step works once. Nothing
skips ads, DRM or access controls.

**Admin page:** set `RKTV_ADMIN_TOKEN` in `.env`, open
`http://127.0.0.1:8001/admin` and enter it. There you can sync sources, hide,
remove or restore series and episodes (removals survive syncs), switch the
whole library off, revoke every playback link, and read the audit log.

The library syncs on startup and every 30 minutes (`sync_interval_minutes`
in `config/vod.json`).

**On Vercel** the library runs *stateless*: each server instance builds its
catalog on its first request (and again every sync interval) in its temp
folder, access steps are signed values instead of database rows (the wait is
still enforced; a completed step stays valid for up to an hour), and the admin
page is read-only. To change what is shown, edit `config/vod.json` and push,
or set `RKTV_VOD_ENABLED=false` to switch the library off. Links are signed
with `RKTV_VOD_SECRET` if set, otherwise with a key derived from the Telegram
session secret, so every instance accepts them.

## Font: BN Oria

The interface uses **BN Oria** when it's installed, with Rubik / Secular One as
fallbacks.

1. Copy your licensed BN Oria file(s) into `static/fonts/` (`.woff2`, `.woff`,
   `.ttf` or `.otf`). Any file name containing "oria" works; a name that also
   contains "bold" is used for bold text.
2. Restart the server and refresh the page with Ctrl+F5.
3. Check http://localhost:8000/health: it should say `"font_installed": true`.
   The terminal also logs which file was found.

BN Oria is a commercial font: make sure your license covers web use
(`@font-face`). Details in `static/fonts/README.md`.

## Security defaults

* Uvicorn listens on **127.0.0.1** only. Do not add `--host 0.0.0.0` unless you
  understand that anyone on your network could then watch and call the API.
* Media is addressed by random ids; no endpoint accepts a path. Ids are
  validated by pattern before lookup.
* Security headers (CSP, `nosniff`, `X-Frame-Options`, no referrer).
* Secrets only via `.env` (git-ignored). The admin endpoint is off by default
  and compares tokens in constant time.
* Logs contain episode ids and hostnames, never URLs or tokens.

---

## Tests

```powershell
pytest            # ~5 seconds
pytest -v         # list every test
```

Covered: episode selection and rotation, automatic transitions, live offset
calculation, standby clock hold, missing / failed / unavailable episodes,
prefetch and prefetch replacement, bounded retries and off-air back-off,
atomic downloads, size and format checks, temporary-file deletion, "not
deleted while a response is still streaming", client disconnects, unused
prefetch cancellation, crash leftovers, concurrent Range requests, Range edge
cases (suffix, open-ended capping, 416, multi-range), path traversal attempts,
admin protection, server-restart recovery, and real MP4 generation with FFmpeg.

Test media is synthetic: a few KB of generated bytes with an MP4 header, plus
one 2-second clip rendered by FFmpeg.

---

## Put it in a private GitHub repository

**With GitHub CLI** (`winget install GitHub.cli`, then `gh auth login`):

```powershell
git init
git add .
git commit -m "Retro Kids TV MVP"
gh repo create retro-kids-tv --private --source . --push
```

**Without the CLI:** on github.com choose **New repository**, name it
`retro-kids-tv`, select **Private**, do not add a README, then:

```powershell
git init
git add .
git commit -m "Retro Kids TV MVP"
git branch -M main
git remote add origin https://github.com/<your-user>/retro-kids-tv.git
git push -u origin main
```

Before pushing, `git status` should show no `.env`, no
`authorized_sources.json`, no `.mp4`/`.part` files, and no `.venv`; all are in
`.gitignore`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "FFmpeg not found" in the log | `pip install imageio-ffmpeg`, or set `RKTV_FFMPEG_PATH` to an `ffmpeg.exe` |
| Page stays on "מיד מתחילים…" | Check the terminal log; `GET /health` shows media states |
| "Refusing to use non-empty directory" | `RKTV_WORKSPACE_DIR` points to a folder with other files; use a new folder |
| "An Application Control policy has blocked this file" | Windows Smart App Control blocks `uvicorn.exe`; start it with `python -m uvicorn ...` instead |
| Port 8000 busy | `python -m uvicorn app.main:app --reload --port 8001` |
| No sound | Browsers block autoplay with sound; press "התחילו לצפות" once |
| Ctrl+C waits for connections | add `--timeout-graceful-shutdown 5` |

## Licensing of bundled assets

The logo (`static/logo.png`, `static/favicon.png`) was supplied by the project
owner. The CSS TV set and demo videos are original to this project. Demo episodes are generated at runtime from FFmpeg's built-in test
sources and a procedurally generated chime. FFmpeg is distributed by the
`imageio-ffmpeg` package under its own (LGPL/GPL) license. Fonts (Rubik,
Secular One) load from Google Fonts under the SIL Open Font License; system
fonts are used if offline.
