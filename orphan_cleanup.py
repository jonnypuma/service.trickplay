"""Scan and remove orphaned .bif files and .trickplay folders without a matching video."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field

import xbmc
import xbmcvfs

from sidecar_storage import extended_length_path, writable_os_path
from trickplay_generator import _VIDEO_EXTENSIONS
from vfs_paths import normalize_vfs_path, vfs_join

_BIF_SUFFIX_RE = re.compile(r"-(?:\d{2,4}|sd|hd|uhd)$", re.IGNORECASE)


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay.orphans] {message}", level)


@dataclass
class OrphanScanResult:
    orphan_bifs: list[str] = field(default_factory=list)
    orphan_trickplay_dirs: list[str] = field(default_factory=list)
    scanned_dirs: int = 0
    cancelled: bool = False

    @property
    def total_count(self) -> int:
        return len(self.orphan_bifs) + len(self.orphan_trickplay_dirs)


def _bif_matches_video_stems(filename: str, video_stems_lower: set[str]) -> bool:
    """True if ``filename`` (e.g. ``Movie-320.bif`` or ``Movie.bif``) matches a video stem."""
    if not filename.lower().endswith(".bif"):
        return True
    base = filename[:-4]
    if not base:
        return True
    if base.lower() in video_stems_lower:
        return True
    stripped = _BIF_SUFFIX_RE.sub("", base)
    if stripped and stripped.lower() in video_stems_lower:
        return True
    return False


def _trickplay_dir_matches_video_stems(
    dirname: str, video_stems_lower: set[str]
) -> bool:
    """True if ``dirname`` (e.g. ``Movie.trickplay``) matches a video stem."""
    lower = dirname.lower()
    if not lower.endswith(".trickplay"):
        return True
    stem = lower[: -len(".trickplay")]
    if not stem:
        return True
    return stem in video_stems_lower


def scan_orphaned_sidecars(
    root_path: str,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> OrphanScanResult:
    """Recursively find orphaned .bif files and .trickplay folders under ``root_path``."""
    result = OrphanScanResult()
    start = normalize_vfs_path(root_path)
    if not start:
        return result

    stack = [start]
    visited: set[str] = set()

    while stack:
        if should_cancel and should_cancel():
            result.cancelled = True
            return result

        current = stack.pop()
        key = current.rstrip("/\\").lower()
        if key in visited:
            continue
        visited.add(key)

        try:
            subdirs, files = xbmcvfs.listdir(current)
        except (OSError, RuntimeError, ValueError):
            continue

        result.scanned_dirs += 1

        video_stems_lower = {
            os.path.splitext(name)[0].lower()
            for name in files
            if os.path.splitext(name)[1].lower() in _VIDEO_EXTENSIONS
        }

        for name in sorted(files):
            if name.lower().endswith(".bif") and not _bif_matches_video_stems(
                name, video_stems_lower
            ):
                result.orphan_bifs.append(vfs_join(current, name))

        next_dirs: list[str] = []
        for sub in sorted(subdirs):
            lower = sub.lower()
            if lower.endswith(".trickplay"):
                if not _trickplay_dir_matches_video_stems(sub, video_stems_lower):
                    result.orphan_trickplay_dirs.append(vfs_join(current, sub))
                # Never recurse into .trickplay folders (inner .bif or tiles belong to it).
                continue
            if lower.startswith("."):
                continue
            next_dirs.append(vfs_join(current, sub))

        # Push in reverse sorted order so DFS visits directories alphabetically.
        stack.extend(reversed(next_dirs))

        if on_progress and result.scanned_dirs % 10 == 0:
            on_progress(result.scanned_dirs, result.total_count)

    return result


def _delete_vfs_file(path: str) -> bool:
    local = writable_os_path(path)
    if local:
        target = extended_length_path(local)
        try:
            if os.path.isfile(target):
                os.remove(target)
                return True
        except OSError:
            pass
    try:
        return bool(xbmcvfs.delete(path))
    except (OSError, RuntimeError, ValueError):
        return False


def _delete_vfs_tree(path: str) -> bool:
    local = writable_os_path(path)
    if local:
        target = extended_length_path(local)
        if os.path.isdir(target):
            try:
                shutil.rmtree(target)
                return True
            except OSError:
                pass
    # VFS recursive delete fallback (nfs://, smb://, etc.).
    try:
        subdirs, files = xbmcvfs.listdir(path)
    except (OSError, RuntimeError, ValueError):
        subdirs, files = [], []

    ok = True
    for fname in files:
        if not _delete_vfs_file(vfs_join(path, fname)):
            ok = False
    for sub in subdirs:
        if not _delete_vfs_tree(vfs_join(path, sub)):
            ok = False
    try:
        if not xbmcvfs.rmdir(path, force=True):
            ok = False
    except TypeError:
        try:
            if not xbmcvfs.rmdir(path):
                ok = False
        except (OSError, RuntimeError, ValueError):
            ok = False
    except (OSError, RuntimeError, ValueError):
        ok = False
    return ok


def delete_orphaned_sidecars(
    scan: OrphanScanResult,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[int, int, int]:
    """Delete orphans from ``scan``. Returns ``(deleted_bifs, deleted_dirs, failed)``."""
    deleted_bifs = 0
    deleted_dirs = 0
    failed = 0
    total = scan.total_count
    done = 0

    for bif_path in scan.orphan_bifs:
        if should_cancel and should_cancel():
            break
        done += 1
        if on_progress:
            on_progress(done, total, os.path.basename(bif_path))
        if _delete_vfs_file(bif_path):
            deleted_bifs += 1
            _log(f"Removed orphan .bif: {bif_path}")
        else:
            failed += 1
            _log(f"Failed to remove orphan .bif: {bif_path}", xbmc.LOGWARNING)

    for tp_dir in scan.orphan_trickplay_dirs:
        if should_cancel and should_cancel():
            break
        done += 1
        if on_progress:
            on_progress(done, total, os.path.basename(tp_dir))
        if _delete_vfs_tree(tp_dir):
            deleted_dirs += 1
            _log(f"Removed orphan .trickplay dir: {tp_dir}")
        else:
            failed += 1
            _log(f"Failed to remove orphan .trickplay dir: {tp_dir}", xbmc.LOGWARNING)

    return deleted_bifs, deleted_dirs, failed
