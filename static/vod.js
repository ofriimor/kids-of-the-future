/* Kids of the Future: "סדרות לפי בחירה" (video on demand).
 *
 * Live TV stays the default. The mode switch in the header turns the TV into
 * an on-demand player and replaces the TV guide with the series library.
 * Two libraries share this code: VOD (general) and VOD Young (kids and teens);
 * each series carries its section from the server (app/vod/classification.py).
 * The URL hash keeps the place (#vod, #vod/<show id>, #young, #young/<show id>) so Back works.
 *
 * Access steps (for example a sponsor message) are always completed by the
 * viewer: we only open the provider's page when they click, and the server
 * decides whether the step is done.
 */
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const video = $("video");
  const body = document.body;
  const ui = {
    modeSwitch: $("modeSwitch"),
    idle: $("vodIdle"),
    access: $("vodAccess"),
    accessShow: $("vodAccessShow"),
    accessTitle: $("vodAccessTitle"),
    accessMessage: $("vodAccessMessage"),
    accessOpen: $("vodAccessOpen"),
    accessDone: $("vodAccessDone"),
    accessStatus: $("vodAccessStatus"),
    accessCancel: $("vodAccessCancel"),
    prep: $("vodPrep"),
    prepShow: $("vodPrepShow"),
    prepTitle: $("vodPrepTitle"),
    prepBar: $("vodPrepBar"),
    prepStatus: $("vodPrepStatus"),
    prepCancel: $("vodPrepCancel"),
    sponsor: $("vodSponsor"),
    sponsorImage: $("vodSponsorImage"),
    sponsorTitle: $("vodSponsorTitle"),
    sponsorText: $("vodSponsorText"),
    sponsorLink: $("vodSponsorLink"),
    next: $("vodNext"),
    nextTitle: $("vodNextTitle"),
    nextSub: $("vodNextSub"),
    nextPlay: $("vodNextPlay"),
    nextCancel: $("vodNextCancel"),
    error: $("vodError"),
    errorTitle: $("vodErrorTitle"),
    errorSub: $("vodErrorSub"),
    errorRetry: $("vodErrorRetry"),
    spinner: $("spinner"),
    bumper: $("bumper"),
    bumperShow: $("bumperShow"),
    nowShow: $("vodNowShow"),
    nowMeta: $("vodNowMeta"),
    back: $("vodBack"),
    play: $("vodPlay"),
    forward: $("vodForward"),
    seek: $("vodSeek"),
    time: $("vodTime"),
    duration: $("vodDuration"),
    nextButton: $("vodNextButton"),
    list: $("libraryList"),
    showView: $("libraryShow"),
    search: $("librarySearch"),
    state: $("libraryState"),
    grid: $("showGrid"),
    continueBox: $("continueBox"),
    continueCard: $("continueCard"),
    backToList: $("libraryBack"),
    poster: $("showPoster"),
    title: $("showTitle"),
    meta: $("showMeta"),
    desc: $("showDesc"),
    seasonTabs: $("seasonTabs"),
    episodes: $("episodeList"),
  };

  const PROGRESS_KEY = "rktv-vod-progress";
  const LAST_KEY = "rktv-vod-last";
  const NEXT_COUNTDOWN_S = 8;

  const SECTIONS = { vod: { hash: "vod", title: "VOD" }, vod_young: { hash: "young", title: "VOD Young" } };
  const state = {
    enabled: false,
    section: "vod", // which library is on screen
    catalog: null,
    catalogAt: 0,
    show: null, // ShowDetail on screen
    season: null,
    playing: null, // PlayResponse of the loaded episode
    challenge: null, // pending access step {id, episodeId, openedAt}
    seeking: false,
    nextTimer: null,
    accessTimer: null,
    lastSave: 0,
    retried: false,
    job: null, // episode being prepared {id, episodeId, response, timer, ticker, failures}
  };

  // ------------------------------------------------------------ helpers
  const show = (el, visible) => { el.hidden = !visible; };

  function fmt(seconds) {
    if (!isFinite(seconds) || seconds < 0) seconds = 0;
    const s = Math.floor(seconds);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = String(s % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
  }

  function minutes(seconds) {
    if (!seconds) return "";
    const m = Math.round(seconds / 60);
    return m < 1 ? "פחות מדקה" : m === 1 ? "דקה" : `${m} דק׳`;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function epLabel(ep) {
    return `עונה ${ep.season}, פרק ${ep.number}`;
  }

  function loadJSON(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  }
  function saveJSON(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ }
  }

  async function api(url, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const res = await fetch(url, { cache: "no-store", ...options, signal: controller.signal });
      let data = null;
      try { data = await res.json(); } catch { /* empty body */ }
      if (!res.ok) {
        const err = new Error((data && data.detail) || `HTTP ${res.status}`);
        err.status = res.status;
        err.data = data;
        throw err;
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  // ------------------------------------------------------------ progress (resume)
  const progress = loadJSON(PROGRESS_KEY, {});

  function saveProgress(force) {
    const p = state.playing;
    if (!p || !isFinite(video.duration) || video.duration <= 0) return;
    const now = Date.now();
    if (!force && now - state.lastSave < 5000) return;
    state.lastSave = now;
    const done = video.currentTime >= video.duration - 20;
    progress[p.episode.id] = { t: done ? 0 : Math.floor(video.currentTime), d: Math.floor(video.duration), done, at: now };
    const ids = Object.keys(progress);
    if (ids.length > 500) { // keep the most recent 500
      ids.sort((a, b) => progress[a].at - progress[b].at).slice(0, ids.length - 500).forEach((k) => delete progress[k]);
    }
    saveJSON(PROGRESS_KEY, progress);
    saveJSON(LAST_KEY, { showId: p.show_id, showTitle: p.show_title, episodeId: p.episode.id,
                         label: epLabel(p.episode), at: now });
  }

  // ------------------------------------------------------------ mode
  function markTabs() {
    const mode = body.dataset.mode;
    document.querySelectorAll(".mode-button").forEach((b) => b.setAttribute("aria-pressed",
      String(b.dataset.mode === mode && (mode !== "vod" || b.dataset.section === state.section))));
    document.title = mode === "vod" ? `הילדים של העתיד - ${SECTIONS[state.section].title}` : "הילדים של העתיד - שידור חי";
  }

  function setSection(section, { push = true } = {}) {
    if (!SECTIONS[section]) section = "vod";
    const changed = state.section !== section;
    state.section = section;
    if (body.dataset.mode !== "vod") {
      setMode("vod", { push });
      return;
    }
    markTabs();
    if (push) history.pushState(null, "", `#${SECTIONS[section].hash}`);
    if (changed || state.show) showList();
  }

  function setMode(mode, { push = true } = {}) {
    if (mode === "vod" && !state.enabled) mode = "live";
    if (body.dataset.mode === mode) return;
    if (mode === "live") leaveVod();
    body.dataset.mode = mode;
    markTabs();
    document.dispatchEvent(new CustomEvent("rktv:mode", { detail: { mode } }));
    if (mode === "vod") {
      video.pause();
      video.removeAttribute("src");
      video.load();
      show(ui.idle, true);
      renderTransport();
      loadCatalog();
    }
    if (push) history.pushState(null, "", mode === "vod" ? `#${SECTIONS[state.section].hash}` : location.pathname);
  }

  function leaveVod() {
    saveProgress(true);
    clearTimeout(state.nextTimer);
    clearInterval(state.accessTimer);
    state.playing = null;
    state.challenge = null;
    [ui.access, ui.next, ui.error].forEach((p) => show(p, false));
    video.pause();
    video.removeAttribute("src");
    video.load();
  }

  function fromHash() {
    const m = location.hash.match(/^#(vod|young)(?:\/([A-Za-z0-9._-]+))?$/);
    if (!m) {
      setMode("live", { push: false });
      return;
    }
    state.section = m[1] === "young" ? "vod_young" : "vod";
    setMode("vod", { push: false });
    markTabs();
    if (m[2]) openShow(m[2], { push: false });
    else showList();
  }

  // ------------------------------------------------------------ library
  async function loadCatalog(force) {
    if (!force && state.catalog && Date.now() - state.catalogAt < 60000) {
      renderGrid();
      return;
    }
    if (!state.catalog) ui.state.textContent = "טוענים את הספרייה…";
    try {
      const data = await api("/api/vod/shows");
      state.catalog = data.shows;
      state.catalogAt = Date.now();
      renderGrid();
    } catch {
      ui.state.textContent = "לא הצלחנו לטעון את הספרייה. נסו שוב עוד רגע.";
      show(ui.state, true);
    }
  }

  function posterNode(card, cls) {
    const box = el("div", cls);
    box.style.setProperty("--show-color", card.color);
    if (card.poster_url) {
      const img = el("img");
      img.src = card.poster_url;
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.addEventListener("error", () => img.remove());
      box.append(img);
    }
    box.append(el("span", "poster-initial", card.title.trim().charAt(0)));
    return box;
  }

  function renderGrid() {
    const q = ui.search.value.trim().toLowerCase();
    const shows = (state.catalog || []).filter((s) => (s.section || "vod") === state.section)
      .filter((s) => !q || s.title.toLowerCase().includes(q) || s.description.toLowerCase().includes(q));
    ui.grid.replaceChildren();
    show(ui.state, !shows.length);
    if (!state.catalog) return;
    ui.state.textContent = q ? "לא מצאנו סדרה בשם הזה." : "הספרייה ריקה כרגע. פרקים חדשים יופיעו כאן.";
    for (const s of shows) {
      const li = el("li");
      const btn = el("button", "show-card");
      btn.type = "button";
      btn.style.setProperty("--show-color", s.color);
      btn.append(posterNode(s, "card-poster"));
      const text = el("span", "card-text");
      text.append(el("span", "card-title", s.title));
      const parts = [s.season_count > 1 ? `${s.season_count} עונות` : "עונה אחת", `${s.episode_count} פרקים`];
      text.append(el("span", "card-meta", parts.join(" · ")));
      btn.append(text);
      if (s.new_episodes) btn.append(el("span", "card-flag", "חדש"));
      btn.addEventListener("click", () => openShow(s.id));
      li.append(btn);
      ui.grid.append(li);
    }
    renderContinue();
  }

  function renderContinue() {
    const last = loadJSON(LAST_KEY, null);
    const known = last && (state.catalog || []).some((s) => s.id === last.showId && (s.section || "vod") === state.section);
    show(ui.continueBox, !!known && !ui.search.value);
    if (!known) return;
    ui.continueCard.replaceChildren(el("span", "continue-title", last.showTitle), el("span", "continue-meta", last.label));
    ui.continueCard.onclick = () => openShow(last.showId, { autoplay: last.episodeId });
  }

  function showList() {
    show(ui.showView, false);
    show(ui.list, true);
    state.show = null;
    loadCatalog();
  }

  async function openShow(id, { push = true, autoplay = null } = {}) {
    show(ui.list, false);
    show(ui.showView, true);
    ui.title.textContent = "טוענים…";
    ui.meta.textContent = "";
    ui.desc.textContent = "";
    ui.seasonTabs.replaceChildren();
    ui.episodes.replaceChildren();
    if (push) history.pushState(null, "", `#${SECTIONS[state.section].hash}/${id}`);
    try {
      state.show = await api(`/api/vod/shows/${encodeURIComponent(id)}`);
    } catch (err) {
      ui.title.textContent = err.status === 404 ? "הסדרה הזאת כבר לא זמינה" : "לא הצלחנו לטעון את הסדרה";
      return;
    }
    const s = state.show;
    ui.poster.replaceWith(posterNode(s, "show-poster"));
    ui.poster = ui.showView.querySelector(".show-poster");
    ui.title.textContent = s.title;
    ui.meta.textContent = [s.season_count > 1 ? `${s.season_count} עונות` : "עונה אחת", `${s.episode_count} פרקים`].join(" · ");
    ui.desc.textContent = s.description;
    const playing = state.playing && s.seasons.find((x) => x.episodes.some((e) => e.id === state.playing.episode.id));
    const resume = autoplay && s.seasons.find((x) => x.episodes.some((e) => e.id === autoplay));
    renderSeasons((resume || playing || s.seasons[0]).number);
    if (autoplay) playEpisode(autoplay);
  }

  function renderSeasons(active) {
    const s = state.show;
    state.season = active;
    ui.seasonTabs.replaceChildren();
    show(ui.seasonTabs, s.seasons.length > 1);
    for (const season of s.seasons) {
      const tab = el("button", "season-tab", `עונה ${season.number}`);
      tab.type = "button";
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-selected", String(season.number === active));
      tab.addEventListener("click", () => renderSeasons(season.number));
      ui.seasonTabs.append(tab);
    }
    renderEpisodes();
  }

  function renderEpisodes() {
    const season = state.show.seasons.find((x) => x.number === state.season) || state.show.seasons[0];
    ui.episodes.replaceChildren();
    const now = Date.now() / 1000;
    for (const ep of season.episodes) {
      const li = el("li");
      const btn = el("button", "episode");
      btn.type = "button";
      const isNow = state.playing && state.playing.episode.id === ep.id;
      if (isNow) btn.setAttribute("aria-current", "true");
      btn.append(el("span", "episode-num", String(ep.number)));
      const text = el("span", "episode-text");
      const title = ep.title && ep.title !== `פרק ${ep.number}` ? ep.title : `פרק ${ep.number}`;
      text.append(el("span", "episode-title", title));
      const meta = [minutes(ep.duration_seconds)];
      if (ep.expires_at) {
        const hours = Math.max(0, (ep.expires_at - now) / 3600);
        meta.push(hours < 24 ? `זמין עוד ${Math.max(1, Math.round(hours))} שע׳` : `זמין עד ${new Date(ep.expires_at * 1000).toLocaleDateString("he-IL")}`);
      }
      text.append(el("span", "episode-meta", meta.filter(Boolean).join(" · ")));
      const p = progress[ep.id];
      if (p && p.d) {
        const bar = el("span", "episode-progress");
        const fill = el("span");
        fill.style.width = `${p.done ? 100 : Math.min(100, (p.t / p.d) * 100)}%`;
        bar.append(fill);
        text.append(bar);
      }
      btn.append(text);
      const tags = el("span", "episode-tags");
      if (isNow) tags.append(el("span", "tag tag-now", "מתנגן"));
      else if (p && p.done) tags.append(el("span", "tag", "נצפה"));
      if (ep.interactive) tags.append(el("span", "tag tag-sponsor", "חסות"));
      btn.append(tags);
      btn.setAttribute("aria-label", `${epLabel(ep)}: ${title}${ep.interactive ? ", דורש צפייה בהודעת חסות" : ""}`);
      btn.addEventListener("click", () => playEpisode(ep.id));
      li.append(btn);
      ui.episodes.append(li);
    }
  }

  // ------------------------------------------------------------ playback
  function hidePanels() {
    [ui.idle, ui.access, ui.next, ui.error, ui.prep].forEach((p) => show(p, false));
    stopJob();
    clearTimeout(state.nextTimer);
    clearInterval(state.accessTimer);
  }

  function showError(title, sub, retry) {
    hidePanels();
    show(ui.spinner, false);
    ui.errorTitle.textContent = title;
    ui.errorSub.textContent = sub || "";
    show(ui.errorRetry, !!retry);
    ui.errorRetry.onclick = retry || null;
    show(ui.error, true);
  }

  async function playEpisode(episodeId) {
    if (body.dataset.mode !== "vod") setMode("vod");
    saveProgress(true);
    hidePanels();
    show(ui.spinner, true);
    let res;
    try {
      res = await api(`/api/vod/episodes/${encodeURIComponent(episodeId)}/play`, { method: "POST" });
    } catch (err) {
      playFailed(err, episodeId);
      return;
    }
    show(ui.spinner, false);
    route(res);
  }

  // Every play/confirm/job answer goes through here.
  function route(res) {
    if (res.status === "access_required") showAccess(res);
    else if (res.status === "preparing") showPreparing(res);
    else load(res);
  }

  function playFailed(err, episodeId) {
    const d = err.data || {};
    if (err.status === 404) {
      showError("הפרק לא זמין", "ייתכן שהוא הוסר או שתוקפו פג.");
    } else if (d.error === "retrieval_timeout") {
      showError("זה לוקח יותר מדי זמן", "המקור לא הכין את הפרק בזמן. אפשר לנסות שוב.", () => playEpisode(episodeId));
    } else if (d.error === "retrieval_failed") {
      showError("לא הצלחנו להכין את הפרק", d.detail || "המקור לא הצליח להכין את הפרק.",
                d.retryable === false ? null : () => playEpisode(episodeId));
    } else {
      showError("אין קליטה", "המקור לא זמין כרגע. אפשר לנסות שוב בעוד רגע.", () => playEpisode(episodeId));
    }
  }

  // ------------------------------------------------------------ preparing (asynchronous retrieval)
  // The server prepares the episode; meanwhile this shows the site's own sponsor
  // screen and polls the job, then starts the player by itself.
  const MAX_POLL_FAILURES = 4;

  function stopJob() {
    if (!state.job) return;
    clearTimeout(state.job.timer);
    clearInterval(state.job.ticker);
    state.job = null;
  }

  function renderSponsor(sp) {
    show(ui.sponsor, !!sp);
    if (!sp) return;
    ui.sponsorTitle.textContent = sp.title;
    ui.sponsorText.textContent = sp.text;
    show(ui.sponsorImage, !!sp.image_url);
    if (sp.image_url) ui.sponsorImage.src = sp.image_url;
    show(ui.sponsorLink, !!sp.link_url);
    if (sp.link_url) {
      ui.sponsorLink.href = sp.link_url;
      ui.sponsorLink.textContent = sp.link_label || "למידע נוסף";
    }
  }

  function renderPreparing() {
    const job = state.job;
    if (!job) return;
    const p = job.response.preparing;
    const now = Date.now() / 1000 + job.skew;
    let pct;
    let status;
    if (p.ready && p.show_until) {
      const total = Math.max(1, p.show_until - p.started_at);
      pct = Math.min(100, ((now - p.started_at) / total) * 100);
      const left = Math.max(0, Math.ceil(p.show_until - now));
      status = left > 0 ? `מתחיל בעוד ${left} שניות` : "מתחילים…";
    } else {
      const elapsed = Math.max(0, Math.round(now - p.started_at));
      pct = p.progress != null ? p.progress * 100 : Math.min(90, (elapsed / Math.max(1, p.timeout_at - p.started_at)) * 300);
      status = `${p.message || "מכינים את הפרק"} · ${elapsed} שניות`;
    }
    ui.prepTitle.textContent = p.ready ? "הפרק מוכן!" : "מכינים את הפרק…";
    ui.prepBar.style.width = `${Math.max(3, Math.round(pct))}%`;
    ui.prepStatus.textContent = status;
  }

  function showPreparing(res) {
    const sameJob = state.job && state.job.id === res.preparing.job_id;
    if (!sameJob) {
      hidePanels();
      video.pause();
      ui.prepShow.textContent = `${res.show_title} · ${epLabel(res.episode)}`;
      renderSponsor(res.preparing.sponsor);
      show(ui.prep, true);
      state.job = { id: res.preparing.job_id, episodeId: res.episode.id, failures: 0, timer: null, ticker: null,
                    skew: 0, response: res };
      state.job.ticker = setInterval(renderPreparing, 500);
    }
    const job = state.job;
    job.response = res;
    job.skew = res.preparing.server_time - Date.now() / 1000;
    show(ui.spinner, false);
    renderPreparing();
    clearTimeout(job.timer);
    job.timer = setTimeout(() => pollJob(job), Math.max(200, res.preparing.poll_after_seconds * 1000));
  }

  async function pollJob(job) {
    if (state.job !== job) return; // cancelled or replaced
    let res;
    try {
      res = await api(`/api/vod/jobs/${encodeURIComponent(job.id)}`);
    } catch (err) {
      if (state.job !== job) return;
      const transient = !err.status || err.status === 503 || err.status >= 500 && !(err.data && err.data.error);
      if (transient && ++job.failures <= MAX_POLL_FAILURES) {
        // Network hiccup or a busy source: back off and keep the sponsor screen up.
        job.timer = setTimeout(() => pollJob(job), Math.min(10000, 1000 * 2 ** job.failures));
        return;
      }
      const episodeId = job.episodeId;
      stopJob();
      playFailed(err, episodeId);
      return;
    }
    if (state.job !== job) return;
    job.failures = 0;
    if (res.status === "preparing") {
      showPreparing(res);
      return;
    }
    stopJob();
    show(ui.prep, false);
    route(res);
  }

  ui.prepCancel.addEventListener("click", () => {
    stopJob();
    hidePanels();
    show(ui.idle, !state.playing);
  });

  function showAccess(res) {
    const step = res.access;
    hidePanels();
    video.pause();
    state.challenge = { id: res.challenge_id, response: res, openedAt: null };
    ui.accessShow.textContent = `${res.show_title} · ${epLabel(res.episode)}`;
    ui.accessTitle.textContent = step.title;
    ui.accessMessage.textContent = step.message;
    ui.accessOpen.textContent = step.button_label;
    // Only same-site or https links are opened.
    const url = new URL(step.url, location.href);
    ui.accessOpen.href = url.origin === location.origin || url.protocol === "https:" ? url.href : "#";
    ui.accessDone.disabled = true;
    ui.accessStatus.textContent = "";
    show(ui.access, true);
    ui.accessOpen.focus();
  }

  ui.accessOpen.addEventListener("click", () => {
    const ch = state.challenge;
    if (!ch) return;
    // The link opens in a new tab (target=_blank); the countdown here is only a hint,
    // the server checks that the step was really completed.
    ch.openedAt = Date.now();
    const wait = ch.response.access.min_wait_seconds;
    clearInterval(state.accessTimer);
    const tick = () => {
      const left = Math.ceil(wait - (Date.now() - ch.openedAt) / 1000);
      if (left > 0) {
        ui.accessStatus.textContent = `אפשר להמשיך בעוד ${left} שניות`;
      } else {
        ui.accessStatus.textContent = "סיימתם? לחצו על \"לצפייה בפרק\".";
        ui.accessDone.disabled = false;
        clearInterval(state.accessTimer);
      }
    };
    tick();
    state.accessTimer = setInterval(tick, 500);
  });

  ui.accessDone.addEventListener("click", async () => {
    const ch = state.challenge;
    if (!ch) return;
    ui.accessDone.disabled = true;
    ui.accessStatus.textContent = "בודקים…";
    try {
      let proof = null;
      try { proof = localStorage.getItem(`rktv-vod-proof:${ch.id}`); } catch { /* storage unavailable */ }
      const res = await api(`/api/vod/access/${encodeURIComponent(ch.id)}/confirm`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ proof }),
      });
      try { localStorage.removeItem(`rktv-vod-proof:${ch.id}`); } catch { /* storage unavailable */ }
      state.challenge = null;
      clearInterval(state.accessTimer);
      show(ui.access, false);
      route(res);
    } catch (err) {
      if (err.status === 409) {
        const left = Math.ceil((err.data && err.data.remaining_seconds) || 0);
        ui.accessStatus.textContent = ch.openedAt === null || left >= ch.response.access.min_wait_seconds
          ? "עוד לא צפיתם בהודעה. לחצו על הכפתור הירוק כדי לפתוח אותה."
          : `עוד ${left} שניות של הודעת החסות, ואז אפשר להמשיך.`;
        setTimeout(() => { ui.accessDone.disabled = false; }, Math.max(1000, left * 1000));
      } else if (err.data && err.data.error && err.status !== 404) {
        // The step was accepted but the episode couldn't be prepared.
        const episodeId = ch.response.episode.id;
        state.challenge = null;
        clearInterval(state.accessTimer);
        playFailed(err, episodeId);
      } else {
        ui.accessStatus.textContent = "פג תוקף השלב. בחרו את הפרק שוב.";
      }
    }
  });

  ui.accessCancel.addEventListener("click", () => {
    state.challenge = null;
    hidePanels();
    show(ui.idle, !state.playing);
  });

  function load(res) {
    state.playing = res;
    state.retried = false;
    hidePanels();
    show(ui.spinner, true);
    video.muted = false;
    window.rktvMedia.set(video, res);
    video.load();
    const saved = progress[res.episode.id];
    video.addEventListener("loadedmetadata", function seekOnce() {
      video.removeEventListener("loadedmetadata", seekOnce);
      if (saved && !saved.done && saved.t > 5 && saved.t < video.duration - 20) video.currentTime = saved.t;
    });
    video.play().catch(() => { /* the play button is there */ });
    ui.bumperShow.textContent = res.show_title;
    ui.bumper.classList.add("show");
    setTimeout(() => ui.bumper.classList.remove("show"), 4000);
    renderTransport();
    if (state.show && state.show.id === res.show_id) renderEpisodes();
  }

  function playNext() {
    const p = state.playing;
    if (p && p.next_episode_id) playEpisode(p.next_episode_id);
  }

  function offerNext() {
    const p = state.playing;
    saveProgress(true);
    if (!p || !p.next_episode_id) {
      showError("סוף הסדרה", "צפיתם בכל הפרקים. אפשר לבחור סדרה אחרת מהספרייה.");
      return;
    }
    const next = state.show && state.show.seasons.flatMap((s) => s.episodes).find((e) => e.id === p.next_episode_id);
    ui.nextTitle.textContent = "הפרק הבא";
    let left = NEXT_COUNTDOWN_S;
    const label = next ? epLabel(next) : "";
    const tick = () => {
      ui.nextSub.textContent = `${label}${label ? " · " : ""}מתחיל בעוד ${left} שניות`;
      if (left-- <= 0) playNext();
      else state.nextTimer = setTimeout(tick, 1000);
    };
    show(ui.next, true);
    tick();
  }

  ui.nextPlay.addEventListener("click", () => { clearTimeout(state.nextTimer); playNext(); });
  ui.nextCancel.addEventListener("click", () => {
    clearTimeout(state.nextTimer);
    ui.nextSub.textContent = "אפשר לבחור פרק מהרשימה בכל רגע.";
    show(ui.nextPlay, true);
  });

  // ------------------------------------------------------------ transport
  function renderTransport() {
    const p = state.playing;
    const has = !!p;
    [ui.back, ui.play, ui.forward, ui.seek].forEach((b) => { b.disabled = !has; });
    ui.nowShow.textContent = has ? p.show_title : "עוד לא נבחר פרק";
    ui.nowMeta.textContent = has ? `${epLabel(p.episode)}${p.episode.title && p.episode.title !== `פרק ${p.episode.number}` ? ` · ${p.episode.title}` : ""}` : "בחרו סדרה מהספרייה";
    show(ui.nextButton, has && !!p.next_episode_id);
    ui.play.classList.toggle("is-playing", has && !video.paused);
    ui.play.setAttribute("aria-label", has && !video.paused ? "השהיה" : "ניגון");
    updateTime();
  }

  function updateTime() {
    const d = video.duration;
    ui.time.textContent = fmt(video.currentTime);
    ui.duration.textContent = fmt(d);
    if (!state.seeking && isFinite(d) && d > 0) ui.seek.value = String(Math.round((video.currentTime / d) * 1000));
  }

  ui.play.addEventListener("click", () => (video.paused ? video.play().catch(() => {}) : video.pause()));
  ui.back.addEventListener("click", () => { video.currentTime = Math.max(0, video.currentTime - 10); });
  ui.forward.addEventListener("click", () => {
    if (isFinite(video.duration)) video.currentTime = Math.min(video.duration - 0.5, video.currentTime + 10);
  });
  ui.seek.addEventListener("input", () => {
    state.seeking = true;
    if (isFinite(video.duration)) ui.time.textContent = fmt((ui.seek.value / 1000) * video.duration);
  });
  ui.seek.addEventListener("change", () => {
    if (isFinite(video.duration)) video.currentTime = (ui.seek.value / 1000) * video.duration;
    state.seeking = false;
  });
  ui.nextButton.addEventListener("click", playNext);

  const isVod = () => body.dataset.mode === "vod";
  video.addEventListener("timeupdate", () => { if (isVod()) { updateTime(); saveProgress(false); } });
  video.addEventListener("play", () => { if (isVod()) renderTransport(); });
  video.addEventListener("pause", () => { if (isVod()) { renderTransport(); saveProgress(true); } });
  video.addEventListener("waiting", () => { if (isVod() && state.playing) show(ui.spinner, true); });
  video.addEventListener("playing", () => { if (isVod()) { show(ui.spinner, false); show(ui.idle, false); } });
  video.addEventListener("canplay", () => { if (isVod()) show(ui.spinner, false); });
  video.addEventListener("loadedmetadata", () => { if (isVod()) updateTime(); });
  video.addEventListener("ended", () => { if (isVod()) offerNext(); });
  video.addEventListener("error", () => {
    if (!isVod() || !state.playing || !video.getAttribute("src")) return;
    const p = state.playing;
    const resumeAt = video.currentTime;
    if (window.rktvMedia.fallback(video, p)) {
      if (resumeAt > 0) video.addEventListener("loadedmetadata", () => { video.currentTime = resumeAt; }, { once: true });
      video.play().catch(() => {});
      return;
    }
    if (!state.retried) {
      // Most often an expired or revoked link: ask for a fresh one and continue where we were.
      state.retried = true;
      const at = video.currentTime;
      api(`/api/vod/episodes/${encodeURIComponent(p.episode.id)}/play`, { method: "POST" }).then((res) => {
        if (res.status !== "ok") return route(res);
        state.playing = res;
        window.rktvMedia.set(video, res);
        video.addEventListener("loadedmetadata", () => { video.currentTime = at; }, { once: true });
        video.play().catch(() => {});
      }).catch(() => showError("הפרק לא זמין", "ייתכן שהוא הוסר או שתוקפו פג."));
      return;
    }
    showError("אין קליטה", "לא הצלחנו לנגן את הפרק.", () => playEpisode(p.episode.id));
  });

  document.addEventListener("keydown", (e) => {
    if (!isVod() || !state.playing || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target instanceof HTMLInputElement && e.target.type !== "range") return;
    if (e.target instanceof HTMLButtonElement && (e.key === " " || e.key === "Enter")) return;
    if (e.key === " " || e.key === "k" || e.key === "ל") {
      e.preventDefault();
      ui.play.click();
    } else if (e.key === "ArrowLeft") { // RTL: left is "forward"
      e.preventDefault();
      ui.forward.click();
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      ui.back.click();
    }
  });

  window.addEventListener("pagehide", () => saveProgress(true));
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") saveProgress(true); });

  // ------------------------------------------------------------ wiring
  ui.modeSwitch.addEventListener("click", (e) => {
    const btn = e.target.closest(".mode-button");
    if (!btn) return;
    if (btn.dataset.mode === "vod") setSection(btn.dataset.section);
    else setMode(btn.dataset.mode);
  });
  ui.search.addEventListener("input", renderGrid);
  ui.backToList.addEventListener("click", () => {
    history.pushState(null, "", `#${SECTIONS[state.section].hash}`);
    showList();
  });
  window.addEventListener("popstate", fromHash);

  async function init() {
    body.dataset.mode = "live";
    try {
      const status = await api("/api/vod/status");
      state.enabled = !!status.enabled;
    } catch {
      state.enabled = false;
    }
    show(ui.modeSwitch, state.enabled);
    if (state.enabled && /^#(vod|young)/.test(location.hash)) fromHash();
  }
  init();
})();
