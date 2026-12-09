"use strict";
// Video links point at the video server (gateway); each also has a backup through
// the site. Some browsers refuse the gateway address (for example on a device that
// is on the gateway's own Tailscale network, where it resolves to a private IP):
// then the backup is used, and kept for the rest of the visit.
window.rktvMedia = (() => {
  const KEY = "rktv-direct-blocked";
  let blocked = false;
  try { blocked = sessionStorage.getItem(KEY) === "1"; } catch { /* private mode */ }
  return {
    pick(media) {
      return blocked && media.fallback_url ? media.fallback_url : media.url;
    },
    // Called from a video "error" event: true when it switched to the backup.
    fallback(video, media) {
      if (!media || !media.fallback_url) return false;
      const fb = new URL(media.fallback_url, location.href).href;
      if (video.src === fb) return false;
      const neverLoaded = video.readyState === 0;
      const refused = video.error && video.error.code === 4;
      if (!(neverLoaded || refused)) return false;
      blocked = true;
      try { sessionStorage.setItem(KEY, "1"); } catch { /* fine */ }
      video.src = fb;
      video.load();
      return true;
    },
  };
})();
