"""Filesystem helpers for the temporary workspace.

The workspace is a dedicated directory (default: ``%TEMP%\\retro-kids-tv``).
It is marked with a marker file; the app refuses to use (and therefore never
cleans) a non-empty directory that lacks the marker, so a misconfigured
``RKTV_WORKSPACE_DIR`` can never delete your own videos.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

MARKER_NAME = ".retro-kids-tv-workspace"
MEDIA_SUFFIXES = {".mp4", ".part", ".raw"}


class WorkspaceError(RuntimeError):
    pass


def prepare_workspace(root: Path) -> Path:
    """Create/validate the workspace and return its ``media`` subdirectory."""
    root = root.resolve()
    marker = root / MARKER_NAME
    if root.exists():
        if not root.is_dir():
            raise WorkspaceError(f"Workspace path {root} is not a directory")
        if not marker.exists() and any(root.iterdir()):
            raise WorkspaceError(
                f"Refusing to use non-empty directory {root} as workspace: it was not created "
                "by Kids of the Future. Point RKTV_WORKSPACE_DIR to a new or empty folder."
            )
    root.mkdir(parents=True, exist_ok=True)
    marker.write_text("Temporary files for Kids of the Future. Safe to delete when the app is stopped.\n", encoding="utf-8")
    media = root / "media"
    media.mkdir(exist_ok=True)
    return media


def safe_unlink(path: Path) -> bool:
    """Delete a file. Returns True if it no longer exists.

    On Windows a file that is still open (by us, an antivirus scanner, or a
    lingering child process) cannot be deleted: PermissionError. We report
    failure and let the caller retry later instead of crashing.
    """
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return True
    except (PermissionError, OSError) as exc:
        log.debug("Could not delete %s yet: %s", path.name, exc)
        return False


def media_files(media_dir: Path) -> list[Path]:
    try:
        return [p for p in media_dir.iterdir() if p.is_file() and p.suffix in MEDIA_SUFFIXES]
    except FileNotFoundError:
        return []


def clean_media_dir(media_dir: Path, keep: set[Path] | None = None) -> tuple[int, int]:
    """Delete stale media/partial files. Returns (deleted, still_locked)."""
    keep = {p.resolve() for p in (keep or set())}
    deleted = locked = 0
    for p in media_files(media_dir):
        if p.resolve() in keep:
            continue
        if safe_unlink(p):
            deleted += 1
        else:
            locked += 1
    return deleted, locked


def dir_size(media_dir: Path) -> int:
    total = 0
    for p in media_files(media_dir):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total
