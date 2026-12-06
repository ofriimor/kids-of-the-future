/* VOD admin page. The token stays in this tab only (sessionStorage). */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const KEY = "rktv-admin-token";
  let token = sessionStorage.getItem(KEY) || "";
  let readOnly = false;

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const when = (t) => (t ? new Date(t * 1000).toLocaleString("he-IL") : "—");
  const STATUS = { active: "פעיל", hidden: "מוסתר", removed: "הוסר" };

  function message(text, kind) {
    $("msg").textContent = text || "";
    $("msg").dataset.kind = kind || "";
  }

  async function call(method, url, body) {
    const res = await fetch(url, {
      method,
      cache: "no-store",
      headers: { "X-Admin-Token": token, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    if (!res.ok) {
      const err = new Error((data && data.detail) || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // Destructive buttons ask once more inline (no browser dialogs).
  function confirmButton(btn, label, action) {
    let armed = false;
    btn.addEventListener("click", async () => {
      if (!armed) {
        armed = true;
        const original = btn.textContent;
        btn.textContent = label;
        btn.classList.add("confirm");
        setTimeout(() => { armed = false; btn.textContent = original; btn.classList.remove("confirm"); }, 4000);
        return;
      }
      armed = false;
      await action();
    });
  }

  function statusButtons(kind, item) {
    const box = el("span", "admin-row");
    const set = (status) => async () => {
      try {
        await call("POST", `/api/admin/vod/${kind}/${encodeURIComponent(item.id)}/status`, { status });
        message(`${item.title || item.id}: ${STATUS[status]}`);
        load();
      } catch (e) { message(e.message, "error"); }
    };
    if (readOnly) return box;
    if (item.status !== "active") {
      const b = el("button", "mini", "החזרה"); b.type = "button"; b.onclick = set("active"); box.append(b);
    }
    if (item.status === "active") {
      const b = el("button", "mini", "הסתרה"); b.type = "button"; b.onclick = set("hidden"); box.append(b);
    }
    if (item.status !== "removed") {
      const b = el("button", "mini danger", "הסרה"); b.type = "button";
      confirmButton(b, "לאשר הסרה?", set("removed"));
      box.append(b);
    }
    return box;
  }

  function chip(text, kind) { return el("span", `chip chip-${kind}`, text); }

  function render(data) {
    document.querySelectorAll("#kill, #revoke, #syncAll").forEach((b) => { b.hidden = !!data.read_only; });
    if (data.read_only) {
      message("תצוגה בלבד באתר הזה (Vercel): כדי לשנות, ערכו את config/vod.json ופרסמו מחדש.");
    }
    $("stateChip").replaceWith(Object.assign(
      chip(data.enabled ? "הספרייה פעילה" : "הספרייה כבויה", data.enabled ? "ok" : "off"), { id: "stateChip" }));
    $("kill").textContent = data.kill_switch ? "הפעלת הספרייה מחדש" : "כיבוי הספרייה (מתג חירום)";
    $("kill").dataset.on = String(data.kill_switch);

    const tbody = $("providers");
    tbody.replaceChildren();
    for (const p of data.providers) {
      const tr = el("tr");
      const st = p.status || {};
      const name = el("td");
      name.append(el("strong", "", p.title), el("div", "muted mono", p.id));
      const sync = el("td");
      sync.append(
        p.running ? chip(st.last_status === "ok" ? "תקין" : st.last_status || "עוד לא", st.last_status === "ok" ? "ok" : "warn")
                  : chip("כבוי", "off"),
        el("div", "muted", when(st.last_attempt)));
      if (st.last_error) sync.append(el("div", "muted", st.last_error));
      if (st.stats && st.stats.shows !== undefined) sync.append(el("div", "muted", `${st.stats.shows} סדרות · ${st.stats.episodes} פרקים`));
      const act = el("td");
      if (p.running && !data.read_only) {
        const b = el("button", "mini", "סנכרון");
        b.type = "button";
        b.onclick = () => sync1(p.id);
        act.append(b);
      }
      tr.append(name, el("td", "mono", p.type), el("td", "", p.license || "—"),
                el("td", "mono", [`allow: ${p.allow.join(", ") || "(ריק = כלום)"}`, p.deny.length ? `deny: ${p.deny.join(", ")}` : ""].filter(Boolean).join(" · ")),
                sync, act);
      tbody.append(tr);
    }

    const shows = $("shows");
    shows.replaceChildren();
    if (!data.shows.length) shows.append(el("p", "muted", "אין עדיין סדרות. הפעילו מקור תוכן וסנכרנו."));
    for (const s of data.shows) {
      const d = el("details");
      const sum = el("summary");
      sum.append(el("strong", "", s.title),
                 chip(STATUS[s.status], s.status === "active" ? "ok" : "off"),
                 s.available ? el("span", "muted", `${s.episodes.length} פרקים`) : chip("לא זמין במקור", "warn"),
                 el("span", "muted mono", s.provider_id),
                 statusButtons("show", s));
      d.append(sum);
      const t = el("table");
      const tb = el("tbody");
      for (const e of s.episodes) {
        const tr = el("tr");
        const flags = [];
        if (!e.available) flags.push(chip("לא זמין", "warn"));
        if (e.interactive) flags.push(chip("חסות", "warn"));
        if (e.expires_at) flags.push(chip(`תוקף: ${when(e.expires_at)}`, e.playable ? "ok" : "off"));
        const f = el("td"); f.append(...flags);
        const a = el("td"); a.append(statusButtons("episode", { ...e, title: `${s.title} ${e.season}/${e.number}` }));
        tr.append(el("td", "", `עונה ${e.season} פרק ${e.number}`), el("td", "", e.title), el("td", "", STATUS[e.status]), f, a);
        tb.append(tr);
      }
      t.append(tb);
      d.append(t);
      shows.append(d);
    }

    const audit = $("audit");
    audit.replaceChildren();
    for (const a of data.audit) {
      const tr = el("tr");
      tr.append(el("td", "", when(a.at)), el("td", "mono", a.actor), el("td", "mono", a.action), el("td", "mono", a.target), el("td", "muted", a.detail));
      audit.append(tr);
    }
    if (!data.audit.length) {
      const tr = el("tr"); tr.append(el("td", "muted", "עוד אין פעולות")); audit.append(tr);
    }
  }

  async function load() {
    try {
      const data = await call("GET", "/api/admin/vod");
      $("panel").hidden = false;
      $("logout").hidden = false;
      readOnly = !!data.read_only;
      render(data);
    } catch (e) {
      $("panel").hidden = true;
      message(e.status === 401 ? "קוד הניהול שגוי" : e.status === 403 ? "הניהול כבוי: הגדירו RKTV_ADMIN_TOKEN בקובץ .env" : e.message, "error");
      if (e.status === 401) { sessionStorage.removeItem(KEY); token = ""; }
    }
  }

  async function sync1(providerId) {
    message("מסנכרנים…");
    try {
      const r = await call("POST", "/api/admin/vod/sync", { provider_id: providerId || null });
      message(r.results.map((x) => `${x.provider_id}: ${x.status}${x.detail ? ` (${x.detail})` : ""}`).join(" · "));
    } catch (e) { message(e.message, "error"); }
    load();
  }

  $("login").addEventListener("submit", (e) => {
    e.preventDefault();
    token = $("token").value.trim();
    sessionStorage.setItem(KEY, token);
    $("token").value = "";
    message("");
    load();
  });
  $("logout").addEventListener("click", () => {
    sessionStorage.removeItem(KEY);
    token = "";
    $("panel").hidden = true;
    $("logout").hidden = true;
    message("יצאתם מהניהול.");
  });
  $("kill").addEventListener("click", async () => {
    const on = $("kill").dataset.on !== "true";
    try {
      await call("POST", "/api/admin/vod/kill-switch", { on });
      message(on ? "הספרייה כובתה. הצופים לא רואים אותה עכשיו." : "הספרייה פעילה שוב.");
    } catch (e) { message(e.message, "error"); }
    load();
  });
  confirmButton($("revoke"), "לבטל את כל הקישורים?", async () => {
    try {
      await call("POST", "/api/admin/vod/revoke-links");
      message("כל קישורי הצפייה בוטלו. צופים יקבלו קישור חדש כשיבחרו פרק.");
    } catch (e) { message(e.message, "error"); }
    load();
  });
  $("syncAll").addEventListener("click", () => sync1(null));

  if (token) load();
})();
