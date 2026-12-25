"""Video on demand: pick a series and watch it from the start.

Provider-agnostic: content comes in through ``VodProvider`` implementations
(``app.vod.providers``) configured in ``config/vod.json``, is filtered by a
per-provider allowlist, stored in SQLite by the sync pipeline, and played
through short-lived signed links. See docs/GUIDE.md > "Video on demand".
"""
