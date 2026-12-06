/* Sample sponsor page for the mock VOD provider.
 * Tells the server when it was opened; the server decides when the step is done. */
"use strict";
(async () => {
  const $ = (id) => document.getElementById(id);
  const id = location.pathname.split("/").pop();
  const status = $("status");
  // On some hosts the server keeps no state: it hands back a signed "opened at"
  // proof, which the player tab (same site) sends along when the viewer continues.
  const proofKey = `rktv-vod-proof:${id}`;
  let saved = null;
  try { saved = localStorage.getItem(proofKey); } catch { /* storage unavailable */ }
  let info;
  try {
    const res = await fetch(`/api/vod/access/${encodeURIComponent(id)}/opened`, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ proof: saved }),
    });
    if (!res.ok) throw new Error(String(res.status));
    info = await res.json();
    if (info.proof) {
      try { localStorage.setItem(proofKey, info.proof); } catch { /* storage unavailable */ }
    }
  } catch {
    $("title").textContent = "הקישור הזה כבר לא בתוקף";
    $("text").textContent = "חזרו לאתר ובחרו את הפרק שוב.";
    status.textContent = "";
    $("count").textContent = "!";
    return;
  }
  $("text").textContent = `${info.show_title} · עונה ${info.season}, פרק ${info.episode}`;
  const end = Date.now() + info.remaining_seconds * 1000;
  const ring = document.querySelector(".sponsor-ring");
  const tick = () => {
    const left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    $("count").textContent = String(left);
    ring.style.setProperty("--p", String(info.wait_seconds ? 1 - left / info.wait_seconds : 1));
    if (left > 0) {
      status.textContent = `עוד ${left} שניות`;
      setTimeout(tick, 250);
    } else {
      status.textContent = "סיימתם! חזרו ללשונית של האתר ולחצו על \"לצפייה בפרק\".";
      $("close").hidden = false;
    }
  };
  tick();
  $("close").addEventListener("click", () => {
    window.close();
    status.textContent = "אפשר לסגור את הלשונית הזאת ולחזור לאתר.";
  });
})();
