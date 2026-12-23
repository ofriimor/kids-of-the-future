"""Browser-ready copies of episodes whose original file browsers can't play.

Some episodes reach us as AVI, FLV, MKV or WebM. ``scripts.convert_media``
makes an MP4 (H.264 + AAC) copy of each, on this computer, and records it in
``data/converted/index.json``::

    {"<doc_id>": {"episode_id": "s43:d...", "size": 123, "source_size": 456,
                  "source_mime": "video/x-msvideo", "video": "copy|h264",
                  "audio": "copy|aac|none", "duration": 1440.5, ...}}

The file itself is ``data/converted/<doc_id>.mp4``. The episode keeps its id,
so links, "continue watching" and the schedule keep pointing at it; the
catalog lists it with the copy's size and type (``apply_to_catalog``) and the
gateway serves those bytes from disk instead of Telegram.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from app.catalog import Catalog

READ_CHUNK = 512 * 1024


class ConvertedStore:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.index_path = folder / "index.json"
        self._index: dict[str, dict] = {}
        self._mtime: float | None = None

    # ------------------------------------------------------------ index
    def index(self) -> dict[str, dict]:
        """The index, re-read when the file changes (the converter runs as another process)."""
        try:
            mtime = self.index_path.stat().st_mtime
        except FileNotFoundError:
            self._index, self._mtime = {}, None
            return self._index
        if mtime != self._mtime:
            try:
                self._index = json.loads(self.index_path.read_text(encoding="utf-8"))
                self._mtime = mtime
            except (OSError, ValueError):
                pass  # half-written by the converter: keep the previous one and try again next time
        return self._index

    def save_entry(self, doc_id: int, entry: dict) -> None:
        index = dict(self.index())
        index[str(doc_id)] = entry
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.index_path)

    def path(self, doc_id: int) -> Path:
        return self.folder / f"{doc_id}.mp4"

    def lookup(self, doc_id: int, size: int) -> Path | None:
        """The converted file for this document, if it exists and is exactly ``size`` bytes."""
        entry = self.index().get(str(doc_id))
        if not entry or entry.get("size") != size:
            return None
        path = self.path(doc_id)
        try:
            return path if path.stat().st_size == size else None
        except OSError:
            return None

    def total_bytes(self) -> int:
        return sum(int(e.get("size", 0)) for e in self.index().values())


def read_range(path: Path, start: int, end: int) -> Iterator[bytes]:
    """Bytes ``start..end`` (inclusive) of a file, in 512 KB pieces."""
    with path.open("rb") as f:
        f.seek(start)
        left = end - start + 1
        while left > 0:
            data = f.read(min(READ_CHUNK, left))
            if not data:
                break
            left -= len(data)
            yield data


def apply_to_catalog(catalog: Catalog, store: ConvertedStore) -> int:
    """List converted episodes with their MP4 copy. Returns how many were changed.

    Only an entry whose original (doc id and size) still matches the catalog is
    applied, so a file the source has replaced is never served for it.
    """
    index = store.index()
    changed = 0
    for i, ep in enumerate(catalog.episodes):
        entry = index.get(str(ep.doc_id))
        if not entry or not store.path(ep.doc_id).exists():
            continue
        original_size = ep.source_size or ep.size
        if entry.get("source_size") != original_size:
            continue
        update = {
            "size": int(entry["size"]),
            "mime_type": "video/mp4",
            "source_size": original_size,
            "source_mime": ep.source_mime or entry.get("source_mime", ep.mime_type),
        }
        if entry.get("duration"):
            update |= {"duration_seconds": round(float(entry["duration"]), 2), "duration_estimated": False}
        new = ep.model_copy(update=update)
        if new != ep:
            catalog.episodes[i] = new
            changed += 1
    return changed
