# Adding a content source to the VOD library

This guide is for connecting a new source (a Telegram bot, a video platform,
a partner's API) to the "סדרות לפי בחירה" library. It describes what the
platform already does, what a source has to support, and why some sources
can't be connected as they are.

## The viewer's flow

1. The viewer picks an episode.
2. The server asks the source's provider to prepare it (`start_retrieval`).
3. While it's being prepared, the TV shows **the site's own sponsor screen**
   (`sponsor` in `config/vod.json`) with a progress bar and countdown.
4. The page polls `GET /api/vod/jobs/{job}`. When the provider reports
   "ready" and the sponsor's minimum time is over, the player starts by itself.
5. If the source requires a step from the viewer (its own ad, a consent
   screen), that comes first as an **access step**. The viewer completes it
   themselves on the source's own page, the source confirms it, and only then
   does preparation start.

The sponsor screen is this site's own ad. It never replaces or hides an ad
that a source requires.

## What's already built

| Part | Where |
|---|---|
| Source adapter interface (`discover`, `open_range`, `access_step`/`verify_access`, `start_retrieval`/`check_retrieval`, `capabilities`) | `app/vod/providers/base.py` |
| Asynchronous preparation jobs: signed job ids (work across serverless instances), polling interval set by the source, overall timeout (`retrieval_timeout_seconds`), failed / timeout / busy errors | `app/vod/service.py`, `app/vod/api.py` |
| The site's sponsor screen: title, text, image, link (unsafe URLs are dropped), minimum display time | `SponsorConfig` in `app/vod/config.py`, `#vodPrep` in `static/index.html`, `static/vod.js` |
| Polling with backoff (up to 4 network or busy errors in a row), cancel, retry, separate messages for "failed", "took too long" and "not reachable" | `static/vod.js` (`pollJob`, `playFailed`) |
| Expiring links: playback links are signed and expire (`RKTV_VOD_LINK_TTL_MINUTES`). On expiry the player gets a fresh link and continues from the same second. Telegram file references are refreshed automatically. | `app/vod/tokens.py`, `static/vod.js`, `app/telegram_stream.py` |
| Viewer access steps (a source's own required step, completed by the viewer) | `access_step` / `verify_access`, `/vod/sponsor/*` |
| Allowlist for each source, admin page, kill switch, audit log | `config/vod.json`, `/admin` |
| Mock source that exercises all of the above (`retrieval_seconds`, `retrieval_fail_every`, `interactive_every`) | `app/vod/providers/mock.py` |
| Audience libraries (VOD / VOD Young): a new source's series start in VOD, flagged for review, until classified or overridden | `config/classification.json`, `app/vod/classification.py` |
| Files browsers can't play (AVI, FLV, MKV, WebM): browser-ready MP4 copies, remuxed when possible, re-encoded only when needed, served by the gateway under the same ids and signed links | `scripts/convert_media.py`, `app/media_convert.py`, `app/converted.py` |
| Real season/episode numbers from the source's file names (only where they're unambiguous) | `app/episode_numbers.py`, `scripts/fix_episode_numbers.py` |
| Tests | `tests/test_vod_retrieval.py`, `tests/test_vod.py`, `tests/test_vod_providers.py`, `tests/test_convert.py` |

To try the full flow locally, enable the `samples` provider and the sponsor
screen in `config/vod.json`:

```json
"sponsor": {"enabled": true, "title": "...", "text": "...", "min_seconds": 8},
...
{"id": "samples", "type": "mock", "enabled": true,
 "options": {"retrieval_seconds": 6, "retrieval_fail_every": 0, "interactive_every": 0}}
```

## What a source needs to support

A source can be connected if it offers all of the following. Each item lists
the provider method or capability that relies on it.

| Requirement | Why | Provider |
|---|---|---|
| **A documented, supported interface** for listing and fetching episodes (an API, a feed, or a channel you own) | A provider can't depend on reproducing a UI meant for people | `capabilities.official_api`, `discover` |
| **Permission to stream the media from this server** (server-side retrieval) | The site fetches and streams the bytes | `capabilities.server_retrieval`, `open_range` |
| **Rights to distribute the content** on this site | Recorded in `license` for each provider and shown in the admin page | `config/vod.json` |
| *Optional:* **an async job API**: "prepare episode X" → job id → status | Lets the site show its sponsor screen while waiting | `start_retrieval`, `check_retrieval` |
| *If the source has a mandatory ad:* either **a verification API** (the source confirms that the viewer saw its ad on the source's own page) **or a partner / revenue-share agreement** that replaces its ad with this site's | Without one of these, the only compliant option is for the viewer to watch the source's ad on the source's own page | `access_step` + `verify_access`, or `capabilities.partner_ads` |

## Telegram bots in particular

* **Telegram's APIs** are the Bot API (for the owner of a bot) and MTProto
  (for a user account). Neither gives a third party a way to get content from
  someone else's bot other than sending it messages as a user, the way a
  person would. A bot has an official interface only if its operator publishes
  one.
* **Server-side retrieval from a bot** works the way the live channel does:
  the site's Telegram login receives the files the bot sends and streams them.
  That fits a bot that simply sends files on request. A bot that sends a file
  only after the user views an ad doesn't fit: the server would have to go
  through the ad on the viewer's behalf.

### What MokaSdarot_Bot would need

It can't be connected as it is, because:

1. It has no published API. Its interface is a chat for people, with a
   "סדרות 🎬" menu.
2. Episodes are released after an **ad step**. If the server or a hidden
   browser went through that step, it would create ad views that nobody saw
   (ad fraud) and bypass the bot's access requirement. This platform doesn't
   do either.
3. It doesn't show that it has the rights to distribute the commercial series
   it offers, and this site would need those rights too.

Any one of the following, **granted by the bot's operator**, would make a
compliant integration possible:

| Missing capability | What it enables |
|---|---|
| A partner API (list series and episodes, a temporary media URL or file for each episode) with authentication for this site | `discover` + `open_range`: a normal provider |
| An ad-verification callback or token: the viewer watches the bot's ad on the bot's page, and the bot confirms it to this site | `access_step` (opens the bot's page) + `verify_access` |
| A revenue-share or white-label agreement that lets this site show its own sponsor screen instead of the bot's ad | `capabilities.partner_ads = True`: the site's sponsor screen is the only ad |
| A license (or the rights holders' consent) for the series | `license` in `config/vod.json` |

With those in place, a `moka` provider is a new file in `app/vod/providers/`
implementing the methods above. It doesn't need any changes to the player,
the API or the sponsor screen.
