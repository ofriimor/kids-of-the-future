"""SQLite storage for the VOD library (Python's built-in sqlite3, no server).

Tables: shows, episodes (with provider-private refs), provider status, access
challenges, settings (kill switch, token epoch) and an append-only audit log.

Admin decisions survive syncs: a show or episode set to "hidden" or "removed"
keeps that status when the provider reports it again.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.vod.models import DiscoveredShow, StoredEpisode, StoredShow

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS shows (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL,
    sort_key TEXT NOT NULL DEFAULT '',
    has_poster INTEGER NOT NULL DEFAULT 0,
    ref TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    available INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id),
    provider_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    season INTEGER NOT NULL,
    number INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    duration_seconds REAL,
    size INTEGER NOT NULL DEFAULT 0,
    mime_type TEXT NOT NULL,
    interactive INTEGER NOT NULL DEFAULT 0,
    expires_at REAL,
    ref TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    available INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS episodes_show ON episodes(show_id, season, number);
CREATE TABLE IF NOT EXISTS providers (
    id TEXT PRIMARY KEY,
    last_attempt REAL,
    last_success REAL,
    last_status TEXT,
    last_error TEXT,
    stats TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS challenges (
    id TEXT PRIMARY KEY,
    episode_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    opened_at REAL,
    verified_at REAL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
"""


def stable_id(*parts: str) -> str:
    """Short, URL-safe, deterministic id from provider-side identifiers."""
    return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


class VodStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # ------------------------------------------------------------ sync
    def apply_discovery(self, provider_id: str, shows: list[DiscoveredShow], now: float) -> dict[str, int]:
        """Upsert what a provider reported; mark what it no longer reports unavailable."""
        stats = {"shows": 0, "episodes": 0, "new_shows": 0, "new_episodes": 0, "gone_shows": 0, "gone_episodes": 0}
        seen_shows: set[str] = set()
        seen_eps: set[str] = set()
        with self._lock:
            db = self._db
            db.execute("BEGIN")
            try:
                for show in shows:
                    sid = f"{provider_id}.{stable_id(provider_id, show.external_id)}"
                    seen_shows.add(sid)
                    stats["shows"] += 1
                    cur = db.execute(
                        "UPDATE shows SET title=?, description=?, color=?, sort_key=?, has_poster=?, ref=?,"
                        " available=1, last_seen=? WHERE id=?",
                        (show.title, show.description, show.color, show.sort_key or show.title,
                         int(show.has_poster), json.dumps(show.ref), now, sid),
                    )
                    if cur.rowcount == 0:
                        db.execute(
                            "INSERT INTO shows (id, provider_id, external_id, title, description, color, sort_key,"
                            " has_poster, ref, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (sid, provider_id, show.external_id, show.title, show.description, show.color,
                             show.sort_key or show.title, int(show.has_poster), json.dumps(show.ref), now, now),
                        )
                        stats["new_shows"] += 1
                    for ep in show.episodes:
                        eid = f"{sid}.{stable_id(provider_id, ep.external_id)}"
                        if eid in seen_eps:
                            continue  # the provider listed the same file twice
                        seen_eps.add(eid)
                        stats["episodes"] += 1
                        values = (ep.season, ep.number, ep.title, ep.description, ep.duration_seconds, ep.size,
                                  ep.mime_type, int(ep.interactive), ep.expires_at, json.dumps(ep.ref))
                        cur = db.execute(
                            "UPDATE episodes SET season=?, number=?, title=?, description=?, duration_seconds=?,"
                            " size=?, mime_type=?, interactive=?, expires_at=?, ref=?, available=1, last_seen=?"
                            " WHERE id=?",
                            (*values, now, eid),
                        )
                        if cur.rowcount == 0:
                            db.execute(
                                "INSERT INTO episodes (season, number, title, description, duration_seconds, size,"
                                " mime_type, interactive, expires_at, ref, id, show_id, provider_id, external_id,"
                                " first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (*values, eid, sid, provider_id, ep.external_id, now, now),
                            )
                            stats["new_episodes"] += 1
                stats["gone_shows"] = self._mark_gone(db, "shows", provider_id, seen_shows)
                stats["gone_episodes"] = self._mark_gone(db, "episodes", provider_id, seen_eps)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return stats

    @staticmethod
    def _mark_gone(db: sqlite3.Connection, table: str, provider_id: str, seen: set[str]) -> int:
        rows = db.execute(f"SELECT id FROM {table} WHERE provider_id=? AND available=1", (provider_id,)).fetchall()
        gone = [r["id"] for r in rows if r["id"] not in seen]
        db.executemany(f"UPDATE {table} SET available=0 WHERE id=?", [(g,) for g in gone])
        return len(gone)

    def update_episode_size(self, episode_id: str, size: int) -> None:
        self._q("UPDATE episodes SET size=? WHERE id=?", (size, episode_id))

    # ------------------------------------------------------------ reads
    @staticmethod
    def _show(row: sqlite3.Row) -> StoredShow:
        d = dict(row)
        d["ref"] = json.loads(d["ref"])
        d["has_poster"], d["available"] = bool(d["has_poster"]), bool(d["available"])
        return StoredShow(**d)

    @staticmethod
    def _episode(row: sqlite3.Row) -> StoredEpisode:
        d = dict(row)
        d["ref"] = json.loads(d["ref"])
        d["interactive"], d["available"] = bool(d["interactive"]), bool(d["available"])
        return StoredEpisode(**d)

    def shows(self, provider_ids: set[str] | None = None) -> list[StoredShow]:
        rows = self._q("SELECT * FROM shows ORDER BY sort_key COLLATE NOCASE, title")
        out = [self._show(r) for r in rows]
        return [s for s in out if provider_ids is None or s.provider_id in provider_ids]

    def show(self, show_id: str) -> StoredShow | None:
        rows = self._q("SELECT * FROM shows WHERE id=?", (show_id,))
        return self._show(rows[0]) if rows else None

    def episodes(self, show_id: str | None = None) -> list[StoredEpisode]:
        if show_id is None:
            rows = self._q("SELECT * FROM episodes ORDER BY show_id, season, number")
        else:
            rows = self._q("SELECT * FROM episodes WHERE show_id=? ORDER BY season, number, title", (show_id,))
        return [self._episode(r) for r in rows]

    def episode(self, episode_id: str) -> StoredEpisode | None:
        rows = self._q("SELECT * FROM episodes WHERE id=?", (episode_id,))
        return self._episode(rows[0]) if rows else None

    def last_change(self) -> float:
        rows = self._q("SELECT MAX(v) AS m FROM (SELECT MAX(last_seen) v FROM shows UNION ALL SELECT MAX(at) FROM audit)")
        return float(rows[0]["m"] or 0)

    # ------------------------------------------------------------ admin
    def set_status(self, table: str, item_id: str, status: str) -> bool:
        if table not in ("shows", "episodes") or status not in ("active", "hidden", "removed"):
            raise ValueError("bad table or status")
        with self._lock:
            return self._db.execute(f"UPDATE {table} SET status=? WHERE id=?", (status, item_id)).rowcount > 0

    def audit(self, actor: str, action: str, target: str = "", detail: str = "") -> None:
        self._q("INSERT INTO audit (at, actor, action, target, detail) VALUES (?,?,?,?,?)",
                (time.time(), actor, action, target, detail[:1000]))

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_setting(self, key: str, value: str) -> None:
        self._q("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))

    # ------------------------------------------------------------ provider status
    def provider_status(self, provider_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM providers WHERE id=?", (provider_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["stats"] = json.loads(d["stats"])
        return d

    def record_provider(self, provider_id: str, *, attempt: float, ok: bool, status: str,
                        error: str = "", stats: dict | None = None) -> None:
        self._q(
            "INSERT INTO providers (id, last_attempt, last_success, last_status, last_error, stats)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET last_attempt=excluded.last_attempt,"
            " last_success=COALESCE(excluded.last_success, providers.last_success),"
            " last_status=excluded.last_status, last_error=excluded.last_error,"
            " stats=CASE WHEN excluded.stats='{}' THEN providers.stats ELSE excluded.stats END",
            (provider_id, attempt, attempt if ok else None, status, error[:500], json.dumps(stats or {})),
        )

    # ------------------------------------------------------------ access challenges
    def create_challenge(self, episode_id: str, now: float) -> str:
        cid = secrets.token_urlsafe(18)
        self._q("INSERT INTO challenges (id, episode_id, created_at) VALUES (?,?,?)", (cid, episode_id, now))
        self._q("DELETE FROM challenges WHERE created_at < ?", (now - 86400,))
        return cid

    def challenge(self, challenge_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        return dict(rows[0]) if rows else None

    def mark_challenge(self, challenge_id: str, field: str, now: float) -> None:
        if field not in ("opened_at", "verified_at"):
            raise ValueError(field)
        # opened_at is set once: reloading the sponsor page doesn't restart the timer
        self._q(f"UPDATE challenges SET {field}=COALESCE({field}, ?) WHERE id=?", (now, challenge_id))
