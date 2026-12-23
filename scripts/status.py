"""Private health report for the site and the Telegram gateway.

    python -m scripts.status
    python -m scripts.status --gateway https://rktv-gw.<tailnet>.ts.net   # test another gateway

Reads the gateway secret from .env and asks the gateway for its numbers
(traffic this month, active viewers, errors, memory, restarts). Nothing here
is public: the site's /status page shows only green or red.
"""

from __future__ import annotations

import json
import sys
import urllib.request

from app.config import load_settings

SITE = "https://kids-of-the-future-gold.vercel.app"


def _get(url: str, token: str | None = None, timeout: float = 30) -> dict | None:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}


def check_gateway(url: str) -> int:
    """Test a gateway end to end (before pointing Vercel at it): health, login, one signed video range."""
    import time

    from app.catalog import load_catalog_file
    from app.media_links import media_key, sign

    s = load_settings()
    token = s.telegram_gateway_token.get_secret_value()
    base = url.rstrip("/")
    health = _get(f"{base}/health") or {}
    login = _get(f"{base}/v1/health", token, timeout=60) or {}
    print(f"{'OK ' if health.get('status') == 'ok' else '!! '}reachable: {health}")
    print(f"{'OK ' if login.get('telegram') == 'ok' else '!! '}Telegram login: {login.get('telegram', login.get('error'))}")
    ep = next(e for e in load_catalog_file(s.catalog_file).episodes if e.playable)
    link = f"{base}/m/{sign(media_key(token), ep, time.time() + 300)}"
    req = urllib.request.Request(link, headers={"Range": "bytes=0-1048575"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            n = len(r.read())
        ok = r.status == 206 and n == 1048576
        print(f"{'OK ' if ok else '!! '}video: {r.status}, {n} bytes in {time.time() - t0:.1f} s")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"!! video: {type(exc).__name__}")
    return 0 if ok and login.get("telegram") == "ok" else 1


def main() -> int:
    s = load_settings()
    token = s.telegram_gateway_token.get_secret_value()
    base = s.telegram_gateway_url.rstrip("/") or f"http://127.0.0.1:{s.gateway_port}"
    site = _get(f"{SITE}/api/status") or {}
    local = _get(f"http://127.0.0.1:{s.gateway_port}/v1/stats", token) or {}
    health = _get(f"http://127.0.0.1:{s.gateway_port}/v1/health", token) or {}
    public = _get(f"{base}/health") if s.telegram_gateway_url else None

    def mark(ok: bool) -> str:
        return "OK " if ok else "!! "

    print(f"{mark(site.get('site', False))}site ({SITE})")
    print(f"{mark(site.get('gateway', False))}site -> gateway")
    print(f"{mark(site.get('telegram', False))}Telegram (as the site sees it)")
    print(f"{mark('error' not in local)}gateway on this computer"
          + (f": up {local.get('up_seconds', 0) // 3600} h, started {local.get('starts')} times" if 'error' not in local else ""))
    if public is not None:
        print(f"{mark(public.get('status') == 'ok')}gateway public address")
    print(f"{mark(health.get('telegram') == 'ok')}Telegram login: {health.get('telegram', health.get('error'))}")
    if "error" not in local:
        print()
        print(f"viewers right now:      {local['active_streams']} (limit {local['max_concurrent']} downloads at once)")
        print(f"video sent this month:  {local['gb_this_month']} GB   by month: {local['gb_by_month']}")
        print(f"requests / errors:      {local['requests']} / {local['errors']} "
              f"(gone: {local['unavailable']}, busy: {local['busy_rejections']})")
        print(f"first byte (ms):        median {local['first_byte_ms_p50']}, 95% {local['first_byte_ms_p95']}")
        print(f"cache:                  {local['cache_mb']} of {local['cache_limit_mb']} MB, "
              f"hits {local['hits']}, shared {local['shared']}, downloads {local['misses']}")
        print(f"memory:                 {local['memory_mb']} MB")
        print(f"rejected requests:      {local['auth_failures']} (forged/expired links: {local['forged_links']})")
    ok = all(site.get(k) for k in ("site", "gateway", "telegram")) and health.get("telegram") == "ok"
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--gateway":
        sys.exit(check_gateway(sys.argv[2]))
    sys.exit(main())
