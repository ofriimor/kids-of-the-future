"use strict";
// Video links point at the video server (gateway); each also has a backup through
// the site. Some browsers refuse or hold the gateway address (for example a device
// on the gateway's own Tailscale network, where the name resolves to a private IP):
// then the backup is used, and kept for the rest of the visit.
window.rktvMedia = (() => {
  const KEY = "rktv-direct-blocked";
  const PATIENCE_MS = 7000; // no sign of the video from the gateway by then: use the backup
  let blocked = false;
  try { blocked = sessionStorage.getItem(KEY) === "1"; } catch { /* private mode */ }

  function useBackup(video, media) {
    const fb = new URL(media.fallback_url, location.href).href;
    const wanted = !video.paused || video.autoplay;
    blocked = true;
    try { sessionStorage.setItem(KEY, "1"); } catch { /* fine */ }
    video.src = fb;
    video.load();
    if (wanted) video.play().catch(() => { /* the play button is there */ });
  }

  function pick(media) {
    return blocked && media.fallback_url ? media.fallback_url : media.url;
  }

  return {
    pick,
    // Point the video at this media, watching the gateway link for a stall.
    set(video, media) {
      const url = pick(media);
      video.src = url;
      if (!media.fallback_url || url === media.fallback_url) return;
      const direct = video.src;
      setTimeout(() => {
        if (video.src === direct && video.readyState === 0 && !blocked) useBackup(video, media);
      }, PATIENCE_MS);
    },
    // Called from a video "error" event: true when it switched to the backup.
    fallback(video, media) {
      if (!media || !media.fallback_url) return false;
      if (video.src === new URL(media.fallback_url, location.href).href) return false;
      const refused = video.readyState === 0 || (video.error && video.error.code === 4);
      if (!refused) return false;
      useBackup(video, media);
      return true;
    },
  };
})();
