<div align="center">

<img src="static/logo.png" alt="הילדים של העתיד" width="190" />

# Kids of the Future

### A private, always-on, 24/7 kids TV channel that runs on your own machine.

**Real live broadcast clock · every viewer sees the same moment · zero files left behind**

<p>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white" />
  <img alt="FFmpeg" src="https://img.shields.io/badge/FFmpeg-007808?style=for-the-badge&logo=ffmpeg&logoColor=white" />
  <img alt="Telegram" src="https://img.shields.io/badge/Telegram-provider-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" />
  <img alt="Docker" src="https://img.shields.io/badge/Docker-ready-2496ED?style=for-the-badge&logo=docker&logoColor=white" />
</p>
<p>
  <img alt="Tests" src="https://img.shields.io/badge/tests-194%20passing-7ED321?style=flat-square" />
  <img alt="UI" src="https://img.shields.io/badge/UI-Hebrew%20RTL-6B2FD6?style=flat-square" />
  <img alt="Frontend" src="https://img.shields.io/badge/frontend-vanilla%20JS-F7DF1E?style=flat-square&logo=javascript&logoColor=black" />
  <img alt="Platform" src="https://img.shields.io/badge/runs%20on-Windows%20%7C%20macOS%20%7C%20Linux-555?style=flat-square" />
</p>

<a href="#-quick-start">Quick start</a> ·
<a href="#-how-it-works">How it works</a> ·
<a href="#-guides">Guides</a>

<br /><br />

<img src="docs/images/screenshot-desktop.png" alt="Kids of the Future, live on desktop" width="100%" />

<sub><i>Live in the browser: the retro TV set, a live progress bar, "up next" and a real schedule built from the server clock.</i></sub>

</div>

---

## ✨ What makes it special

<table>
<tr>
<td width="33%" valign="top">

### 📡 Actually live
Not a playlist that starts when you press play. The channel runs on a **server-side wall clock**, so open it at 18:12 and you join the 18:00 episode at minute 12, just like real TV.

</td>
<td width="33%" valign="top">

### 👯 Everyone in sync
Open it on your laptop, your phone and the living-room TV: **all screens show the same frame**. The browser measures clock skew and corrects drift above 3.5 s.

</td>
<td width="33%" valign="top">

### 🧹 Leaves nothing behind
Every episode is **temporary**. It downloads just in time, plays, then is deleted once no viewer is still reading it. At most two files exist at any moment.

</td>
</tr>
<tr>
<td valign="top">

### ⏭️ Seamless transitions
The next episode is **prefetched in the background**. When one show ends you get static, a "now showing" bumper, and the next show, with no buffering.

</td>
<td valign="top">

### 🎲 Real programming
Series air in catalog order, each with a **random episode** that won't repeat until the whole series has had a turn. The rotation survives restarts.

</td>
<td valign="top">

### 🔌 Pluggable sources
Works instantly with a built-in **demo provider**, or pull authorized content from **HTTPS** files or a **Telegram bot**. Writing your own takes three methods.

</td>
</tr>
</table>

<br />

<table>
<tr>
<td width="62%" valign="top">

### 🎬 Watch a show change

<img src="docs/images/channel-switch.gif" alt="An episode ending and the next one starting" width="100%" />

The guide on the left updates live: one show finishes, the bumper plays, and the next one picks up exactly on schedule.

</td>
<td width="38%" valign="top" align="center">

### 📱 Made for phones too

<img src="docs/images/screenshot-mobile.png" alt="Kids of the Future on a phone" width="260" />

</td>
</tr>
</table>

---

## 🚀 Quick start

Requirements: **Python 3.11+** and nothing else. FFmpeg comes bundled through `imageio-ffmpeg`.

<details open>
<summary><b>Windows (PowerShell / VS Code)</b></summary>

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1        # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install --upgrade pip
pip install -r requirements.txt
pytest                               # ~10-15 seconds
python -m uvicorn app.main:app --reload
```

In VS Code you can also press **F5** and pick *"Kids of the Future (uvicorn --reload)"*. The test explorer is preconfigured for pytest.

</details>

<details>
<summary><b>macOS / Linux</b></summary>

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest
python -m uvicorn app.main:app --reload
```

</details>

<details>
<summary><b>Docker</b></summary>

```bash
docker build -t kids-of-the-future .
docker run --rm -p 8000:8000 kids-of-the-future
```

</details>

Then open **http://localhost:8000**. The first episode renders in a few seconds (*"מיד מתחילים…"*) and the broadcast begins. Demo episodes are 40 to 90 seconds long so you can see transitions quickly.

> [!TIP]
> `python -m uvicorn app.main:app --reload --timeout-graceful-shutdown 5` makes Ctrl+C and reloads finish quickly even while a browser is connected.

**Try the "live" part:** wait 20 seconds, then open the same address in a second window. It joins at the same moment instead of restarting the episode.

---

## 🧠 How it works

```mermaid
flowchart LR
    subgraph Server["ChannelService · ticks once per second"]
        direction LR
        P["Provider<br/><sub>demo · http · telegram</sub>"] --> S["Scheduler<br/><sub>timeline + clock</sub>"]
        S --> V["VideoManager<br/><sub>download · states · readers · delete</sub>"]
        V --> W[("Temp workspace<br/><sub>.part → .mp4</sub>")]
    end
    C["config/shows.json"] --> P
    W --> M["GET /api/media/{id}<br/><sub>HTTP Range · 206</sub>"]
    B["🖥️ Browser"] -- "polls /api/channel/live every ~4 s" --> Server
    M --> B
```

The browser keeps its `<video>` at `serverNow − slot.start`, so every viewer stays on the same frame.

---

## 📚 Guides

| I want to | Read |
|---|---|
| Use my own episodes | [Content providers](docs/GUIDE.md#content-providers) · [Telegram](docs/TELEGRAM.md) |
| Put it online | [Cloud hosting](docs/GUIDE.md#cloud-hosting) · [Always-on gateway](docs/CLOUD-GATEWAY.md) |
| Let viewers pick a series | [Video on demand](docs/GUIDE.md#video-on-demand) · [Add a source](docs/VOD-INTEGRATION.md) |
| Understand the channel | [Live clock](docs/GUIDE.md#the-live-clock) · [Programming](docs/GUIDE.md#programming) · [Temporary files](docs/GUIDE.md#temporary-files) |
| Work on the code | [Project map](docs/GUIDE.md#project-map) · [API](docs/GUIDE.md#api) · [Tests](docs/GUIDE.md#tests) · [Security](docs/GUIDE.md#security) |
| Fix a problem | [Troubleshooting](docs/GUIDE.md#troubleshooting) · [Font](docs/GUIDE.md#font) |

## 📄 Licensing of bundled assets

The logo (`static/logo.png`, `static/favicon.png`) was supplied by the project
owner. The CSS TV set and demo videos are original to this project. Demo episodes are generated at runtime from FFmpeg's built-in test
sources and a procedurally generated chime. FFmpeg is distributed by the
`imageio-ffmpeg` package under its own (LGPL/GPL) license. Fonts (Rubik,
Secular One) load from Google Fonts under the SIL Open Font License; system
fonts are used if offline.

---

<div align="center">

<img src="static/favicon.png" width="48" alt="" />

<sub>Made with 💜 and a lot of nostalgia by <a href="https://github.com/ofriimor">@ofriimor</a></sub>

</div>
