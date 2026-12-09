/* Retro Kids TV player.
 *
 * The server owns the clock. The page polls /api/channel/live, estimates the
 * offset between the server clock and this browser's clock, and keeps the
 * <video> at (serverNow - slot.start). There is no seek bar: it is live TV.
 */
"use strict";

(() => {
  const POLL_MS = 4000;
  const STANDBY_POLL_MS = 1500;
  const SCHEDULE_REFRESH_MS = 20000;
  const DRIFT_TOLERANCE_S = 3.5;
  const MAX_MEDIA_RETRIES = 4;

  const $ = (id) => document.getElementById(id);
  const video = $("video");
  const screen = $("screen");
  const ui = {
    clock: $("clock"),
    liveBadge: $("liveBadge"),
    liveText: $("liveText"),
    standby: $("standby"),
    standbyTitle: $("standbyTitle"),
    standbySub: $("standbySub"),
    intermission: $("intermission"),
    intermissionNext: $("intermissionNext"),
    signalLost: $("signalLost"),
    startOverlay: $("startOverlay"),
    startButton: $("startButton"),
    bumper: $("bumper"),
    bumperShow: $("bumperShow"),
    spinner: $("spinner"),
    powerLed: $("powerLed"),
    nowShow: $("nowShow"),
    nowMeta: $("nowMeta"),
    progress: $("progress"),
    progressFill: $("progressFill"),
    elapsed: $("elapsed"),
    duration: $("duration"),
    nextShow: $("nextShow"),
    nextMeta: $("nextMeta"),
    nextCountdown: $("nextCountdown"),
    nextReady: $("nextReady"),
    scheduleList: $("scheduleList"),
    muteButton: $("muteButton"),
    volume: $("volume"),
    fullscreenButton: $("fullscreenButton"),
    noise: $("noise"),
    stripNow: $("stripNow"),
    stripNext: $("stripNext"),
  };

  const state = {
    live: null,
    skew: null, // serverClock - browserClock, in seconds
    mediaId: null,
    slotId: null,
    failures: 0,
    mediaErrors: 0,
    userStarted: false,
    switching: false,
    pollTimer: null,
    lastScheduleFetch: 0,
    scheduleSlotId: null,
  };

  const prefs = loadPrefs();
  // In "סדרות" (VOD) mode vod.js owns the <video>; the live player only keeps
  // its info up to date and takes the screen back when the mode returns to live.
  const isVod = () => document.body.dataset.mode === "vod";

  // ------------------------------------------------------------ helpers
  const browserNow = () => Date.now() / 1000;
  const serverNow = () => browserNow() + (state.skew ?? 0);

  function fmtDuration(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = String(s % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
  }

  function fmtClock(serverEpoch) {
    const d = new Date((serverEpoch - (state.skew ?? 0)) * 1000);
    return d.toLocaleTimeString("he-IL", { hour: "2-digit", minute: "2-digit", hour12: false });
  }

  function fmtMinutes(seconds) {
    const m = Math.round(seconds / 60);
    return m < 1 ? "פחות מדקה" : m === 1 ? "דקה" : `${m} דק׳`;
  }

  function episodeLabel(slot) {
    const parts = [`עונה ${slot.season}, פרק ${slot.episode}`];
    if (slot.title && slot.title !== `פרק ${slot.episode}`) parts.push(slot.title);
    return parts.join(" | ");
  }

  function show(el, visible) {
    el.hidden = !visible;
  }

  function loadPrefs() {
    try {
      const saved = JSON.parse(localStorage.getItem("rktv-prefs") || "{}");
      return { volume: typeof saved.volume === "number" ? saved.volume : 0.8, muted: !!saved.muted };
    } catch {
      return { volume: 0.8, muted: false };
    }
  }

  function savePrefs() {
    try {
      localStorage.setItem("rktv-prefs", JSON.stringify(prefs));
    } catch {
      /* storage may be unavailable; preferences just won't persist */
    }
  }

  // ------------------------------------------------------------ network
  async function fetchJSON(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const res = await fetch(url, { cache: "no-store", signal: controller.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  }

  async function fetchLive() {
    const t0 = browserNow();
    const data = await fetchJSON("/api/channel/live");
    const t1 = browserNow();
    const sample = data.server_time - (t0 + t1) / 2;
    // First sample is taken as-is; later samples are smoothed.
    state.skew = state.skew === null ? sample : state.skew * 0.8 + sample * 0.2;
    return data;
  }

  async function refreshSchedule(force) {
    const due = browserNow() - state.lastScheduleFetch > SCHEDULE_REFRESH_MS / 1000;
    if (!force && !due) return;
    state.lastScheduleFetch = browserNow();
    try {
      const data = await fetchJSON("/api/channel/schedule");
      renderSchedule(data.slots);
    } catch {
      /* the live poll reports connectivity problems */
    }
  }

  // --------------------------------------------------------------- polling
  function schedulePoll(ms) {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(poll, ms);
  }

  async function poll() {
    let delay = POLL_MS;
    try {
      const data = await fetchLive();
      state.failures = 0;
      show(ui.signalLost, false);
      state.live = data;
      renderInfo(data);
      const slotChanged = data.now && data.now.slot_id !== state.scheduleSlotId;
      if (slotChanged) state.scheduleSlotId = data.now.slot_id;
      refreshSchedule(slotChanged);
      await syncPlayback(data);
      if (data.status !== "on_air") {
        delay = STANDBY_POLL_MS;
      } else if (data.now) {
        const remaining = data.now.end_time - serverNow();
        if (remaining < POLL_MS / 1000 + 1) delay = Math.max(300, remaining * 1000 + 300);
      }
    } catch (err) {
      state.failures += 1;
      if (state.failures >= 2) show(ui.signalLost, true);
      setLive("off_air", "אין קליטה");
      delay = Math.min(15000, 1000 * 2 ** Math.min(state.failures, 4));
    }
    schedulePoll(delay);
  }

  // -------------------------------------------------------------- playback
  async function syncPlayback(data) {
    if (isVod()) return;
    const now = data.now;
    if (data.status !== "on_air" || !now || !now.media) {
      showStandby(data);
      return;
    }
    show(ui.standby, false);

    if (now.media.media_id !== state.mediaId) {
      await switchTo(now);
      return;
    }

    if (state.switching) return;
    const desired = serverNow() - now.start_time;
    if (video.ended || (isFinite(video.duration) && desired >= video.duration - 0.25)) {
      showIntermission();
      return;
    }
    if (video.readyState >= 2 && Math.abs(video.currentTime - desired) > DRIFT_TOLERANCE_S) {
      video.currentTime = Math.max(0, desired);
    }
    if (video.paused && ui.startOverlay.hidden) attemptPlay();
  }

  async function switchTo(slot) {
    const firstLoad = state.mediaId === null;
    state.switching = true;
    state.mediaId = slot.media.media_id;
    state.slotId = slot.slot_id;
    state.mediaErrors = 0;
    show(ui.intermission, false);
    if (!firstLoad) playStatic(650);
    showBumper(slot.show_title);
    try {
      video.src = window.rktvMedia.pick(slot.media);
      video.load();
      await waitForMetadata();
      seekToLive();
      await attemptPlay();
    } catch {
      /* the video "error" handler and the next poll take care of it */
    } finally {
      state.switching = false;
    }
  }

  function waitForMetadata() {
    return new Promise((resolve, reject) => {
      if (video.readyState >= 1) return resolve();
      const done = (ok) => {
        clearTimeout(timer);
        video.removeEventListener("loadedmetadata", onMeta);
        video.removeEventListener("error", onErr);
        ok ? resolve() : reject(new Error("metadata"));
      };
      const onMeta = () => done(true);
      const onErr = () => done(false);
      const timer = setTimeout(() => done(false), 15000);
      video.addEventListener("loadedmetadata", onMeta);
      video.addEventListener("error", onErr);
    });
  }

  function seekToLive() {
    const now = state.live && state.live.now;
    if (!now) return;
    const desired = Math.max(0, serverNow() - now.start_time);
    if (isFinite(video.duration) && desired >= video.duration - 0.25) {
      showIntermission();
      return;
    }
    video.currentTime = desired;
  }

  function applyVolume() {
    video.volume = prefs.volume;
    video.muted = prefs.muted || prefs.volume === 0;
    ui.volume.value = Math.round(prefs.volume * 100);
    ui.muteButton.setAttribute("aria-pressed", String(video.muted));
    ui.muteButton.setAttribute("aria-label", video.muted ? "ביטול השתקה" : "השתקה");
  }

  async function attemptPlay() {
    applyVolume();
    try {
      await video.play();
      if (!video.muted) state.userStarted = true;
      show(ui.startOverlay, false);
    } catch (err) {
      if (err && err.name === "NotAllowedError") {
        // Autoplay with sound is blocked: keep the broadcast running silently
        // behind the "Start watching" button.
        video.muted = true;
        try {
          await video.play();
        } catch {
          /* even muted autoplay is blocked; the button will start it */
        }
        show(ui.startOverlay, true);
      }
    }
  }

  async function startWatching() {
    state.userStarted = true;
    if (prefs.volume === 0) prefs.volume = 0.8;
    prefs.muted = false;
    savePrefs();
    show(ui.startOverlay, false);
    seekToLive();
    await attemptPlay();
  }

  // ---------------------------------------------------------- video events
  video.addEventListener("waiting", () => { if (!isVod()) show(ui.spinner, true); });
  video.addEventListener("playing", () => {
    if (isVod()) return;
    show(ui.spinner, false);
    show(ui.intermission, false);
    ui.powerLed.classList.add("on");
  });
  video.addEventListener("canplay", () => { if (!isVod()) show(ui.spinner, false); });
  video.addEventListener("ended", () => {
    if (isVod()) return;
    showIntermission();
    schedulePoll(800);
  });
  video.addEventListener("error", () => {
    if (isVod() || !state.mediaId) return;
    const now = state.live && state.live.now;
    if (now && now.media && now.media.media_id === state.mediaId && window.rktvMedia.fallback(video, now.media)) {
      waitForMetadata().then(() => { seekToLive(); return attemptPlay(); }).catch(() => {});
      return;
    }
    if (state.switching) return;
    state.mediaErrors += 1;
    if (state.mediaErrors > MAX_MEDIA_RETRIES) {
      // Give up on this file; the next poll decides what is on air now.
      state.mediaId = null;
      schedulePoll(1000);
      return;
    }
    show(ui.spinner, true);
    const mediaId = state.mediaId;
    setTimeout(async () => {
      if (!state.live || !state.live.now || !state.live.now.media) return;
      if (state.live.now.media.media_id !== mediaId || state.mediaId !== mediaId) return;
      try {
        // The newest link: video links are signed and expire, each poll brings a fresh one.
        const fresh = new URL(window.rktvMedia.pick(state.live.now.media), location.href).href;
        if (video.src !== fresh) video.src = fresh;
        video.load();
        await waitForMetadata();
        seekToLive();
        await attemptPlay();
      } catch {
        /* retried on the next error event */
      }
    }, 1000 * state.mediaErrors);
  });

  // ----------------------------------------------------------- rendering
  function setLive(status, text) {
    ui.liveBadge.dataset.status = status;
    ui.liveText.textContent = text;
    ui.powerLed.classList.toggle("on", status === "on_air");
  }

  function renderInfo(data) {
    const labels = { on_air: "שידור חי", standby: "עוד רגע", off_air: "אין שידור" };
    setLive(data.status, labels[data.status]);

    ui.stripNow.textContent = data.now ? data.now.show_title : data.message || "אין שידור כרגע";
    ui.stripNext.textContent = data.next ? data.next.show_title : "עוד לא נקבע";

    if (data.now) {
      ui.nowShow.textContent = data.now.show_title;
      ui.nowMeta.textContent = episodeLabel(data.now);
      ui.duration.textContent = fmtDuration(data.now.duration_seconds);
    } else {
      ui.nowShow.textContent = data.message || "אין שידור כרגע";
      ui.nowMeta.textContent = "";
      ui.duration.textContent = "0:00";
    }

    if (data.next) {
      ui.nextShow.textContent = data.next.show_title;
      ui.nextMeta.textContent = episodeLabel(data.next);
      const ready = data.next.media_state === "READY" || data.next.media_state === "PLAYING";
      ui.nextReady.dataset.ready = String(ready);
      ui.nextReady.textContent = ready ? "מוכן לשידור" : data.next.media_state ? "בהכנה…" : "";
    } else {
      ui.nextShow.textContent = "אין עדיין";
      ui.nextMeta.textContent = "";
      ui.nextReady.textContent = "";
    }
    tick();
  }

  function renderSchedule(slots) {
    ui.scheduleList.replaceChildren();
    if (!slots.length) {
      const li = document.createElement("li");
      li.className = "schedule-empty";
      li.textContent = "לוח השידורים ריק כרגע";
      ui.scheduleList.append(li);
      return;
    }
    let approximate = false; // start times after an estimated duration are estimates too
    slots.forEach((slot, i) => {
      const li = document.createElement("li");
      if (i === 0) li.className = "is-now";
      const time = document.createElement("span");
      time.className = "schedule-time";
      time.dir = "ltr";
      time.textContent = i === 0 ? "עכשיו" : `${approximate ? "~" : ""}${fmtClock(slot.start_time)}`;
      if (approximate) time.title = "שעה משוערת";
      const title = document.createElement("span");
      title.className = "schedule-title";
      title.textContent = slot.show_title;
      const sub = document.createElement("span");
      sub.className = "schedule-sub";
      const length = slot.duration_estimated ? `כ־${fmtMinutes(slot.duration_seconds)}` : fmtMinutes(slot.duration_seconds);
      sub.textContent = `עונה ${slot.season}, פרק ${slot.episode} | ${length}`;
      if (slot.duration_estimated) approximate = true;
      title.append(sub);
      li.append(time, title);
      ui.scheduleList.append(li);
    });
  }

  // Local 2 Hz ticker: progress, countdown and clock follow the server clock.
  function tick() {
    if (state.skew !== null) ui.clock.textContent = fmtClock(serverNow());
    const live = state.live;
    if (!live || !live.now) {
      ui.progressFill.style.width = "0%";
      ui.elapsed.textContent = "0:00";
      ui.nextCountdown.textContent = "";
      return;
    }
    const now = serverNow();
    const elapsed = Math.min(live.now.duration_seconds, Math.max(0, now - live.now.start_time));
    const pct = live.status === "on_air" ? (elapsed / live.now.duration_seconds) * 100 : 0;
    ui.progressFill.style.width = `${pct.toFixed(2)}%`;
    ui.progress.setAttribute("aria-valuenow", String(Math.round(pct)));
    ui.elapsed.textContent = fmtDuration(live.status === "on_air" ? elapsed : 0);
    ui.nextCountdown.textContent = live.next && live.status === "on_air"
      ? `בעוד ${fmtDuration(live.now.end_time - now)}`
      : "";
  }

  function showStandby(data) {
    if (data.status === "off_air") {
      ui.standbyTitle.textContent = data.message || "אין שידור כרגע";
      ui.standbySub.textContent = "השידורים יחזרו ברגע שיהיו פרקים זמינים";
    } else {
      ui.standbyTitle.textContent = "מיד מתחילים…";
      ui.standbySub.textContent = data.now ? `מכינים את ${data.now.show_title}` : "מכינים את הפרק לשידור";
    }
    show(ui.standby, true);
    show(ui.intermission, false);
    if (state.mediaId !== null) {
      state.mediaId = null;
      video.pause();
      video.removeAttribute("src");
      video.load(); // releases the HTTP connection to the old file
    }
  }

  function showIntermission() {
    const next = state.live && state.live.next;
    ui.intermissionNext.textContent = next ? `הבא: ${next.show_title}` : "";
    show(ui.intermission, true);
  }

  let bumperTimer = null;
  function showBumper(title) {
    ui.bumperShow.textContent = title;
    ui.bumper.classList.add("show");
    clearTimeout(bumperTimer);
    bumperTimer = setTimeout(() => ui.bumper.classList.remove("show"), 4500);
  }

  // Channel-change static, drawn on a tiny canvas and scaled up.
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function playStatic(ms) {
    const ctx = ui.noise.getContext("2d");
    if (!ctx) return;
    const { width, height } = ui.noise;
    const img = ctx.createImageData(width, height);
    const until = performance.now() + ms;
    ui.noise.classList.add("active");
    const frame = () => {
      for (let i = 0; i < img.data.length; i += 4) {
        const v = (Math.random() * 255) | 0;
        img.data[i] = img.data[i + 1] = img.data[i + 2] = v;
        img.data[i + 3] = 255;
      }
      ctx.putImageData(img, 0, 0);
      if (!reducedMotion && performance.now() < until) requestAnimationFrame(frame);
    };
    frame();
    setTimeout(() => ui.noise.classList.remove("active"), ms);
  }

  // --------------------------------------------------------------- controls
  ui.startButton.addEventListener("click", startWatching);

  ui.muteButton.addEventListener("click", () => {
    prefs.muted = !video.muted;
    if (!prefs.muted && prefs.volume === 0) prefs.volume = 0.5;
    savePrefs();
    applyVolume();
    if (!prefs.muted) show(ui.startOverlay, false);
  });

  ui.volume.addEventListener("input", () => {
    prefs.volume = Number(ui.volume.value) / 100;
    prefs.muted = prefs.volume === 0;
    savePrefs();
    applyVolume();
  });

  function toggleFullscreen() {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
      return;
    }
    if (screen.requestFullscreen) screen.requestFullscreen().catch(() => {});
    else if (screen.webkitRequestFullscreen) screen.webkitRequestFullscreen();
    else if (video.webkitEnterFullscreen) video.webkitEnterFullscreen(); // iPhone
  }
  ui.fullscreenButton.addEventListener("click", toggleFullscreen);
  screen.addEventListener("dblclick", toggleFullscreen);

  document.addEventListener("keydown", (e) => {
    if (e.target instanceof HTMLInputElement || e.ctrlKey || e.metaKey || e.altKey) return;
    const key = e.key.toLowerCase();
    if (key === "f" || key === "כ") toggleFullscreen();
    if (key === "m" || key === "צ") ui.muteButton.click();
  });

  // Mode switch (vod.js): leaving VOD hands the screen back to the live broadcast.
  document.addEventListener("rktv:mode", (e) => {
    if (e.detail && e.detail.mode === "live") {
      state.mediaId = null;
      state.switching = false;
      show(ui.spinner, false);
      schedulePoll(0);
    } else {
      show(ui.spinner, false);
      show(ui.startOverlay, false);
    }
  });

  // Coming back to the tab: re-sync immediately (timers are throttled in background tabs).
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") schedulePoll(0);
  });
  window.addEventListener("online", () => schedulePoll(0));

  // Report (once, in the console) whether the BN Oria font is installed.
  if (document.fonts && document.fonts.load) {
    document.fonts.load('1em "BN Oria"', "א").then((faces) => {
      if (!faces.length) console.info("BN Oria not installed; using fallback fonts. See static/fonts/README.md");
    }).catch(() => {});
  }

  // ------------------------------------------------------------------ boot
  applyVolume();
  setInterval(tick, 500);
  poll();
})();
