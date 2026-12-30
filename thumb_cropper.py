"""Crop individual trickplay thumbs from Jellyfin sprite tiles into a local cache."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from io import BytesIO
from typing import Callable, Tuple

import xbmc
import xbmcvfs

from ffmpeg_tools import subprocess_hide_window_kwargs
from jellyfin_tiles import (
    download_tile as download_jellyfin_tile,
    is_tile_url as is_jellyfin_tile_url,
)
from pillow_installer import ensure_pillow_loaded
from vfs_paths import local_path as _local_path, redact_addresses

# v5: v4 previews may have been cut from an outdated tile copy.
CACHE_VERSION = "v5"
CACHE_DIR = xbmcvfs.translatePath(
    "special://profile/addon_data/service.trickplay/thumbs/"
)
TEMP_DIR = xbmcvfs.translatePath("special://temp/service.trickplay/")

_FFMPEG_BIN: str | None = None
_FFPROBE_BIN: str | None = None
_FFMPEG_ENV: dict[str, str] | None = None
_PROBE_SIZE_RE = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")

# Debounced cache pruning: avoid full directory scans after every crop.
_PRUNE_CROP_BATCH = 20
_PRUNE_MIN_INTERVAL_SEC = 30.0
_crops_since_prune = 0
_last_prune_at = 0.0
_estimated_cache_bytes = 0
_estimate_valid = False

ThumbCacheKey = Tuple[str, int, int, int, int, float, int]

# In-memory cache index + in-flight crop deduplication.
_INFLIGHT_WAIT_SEC = 30.0
_memory_cache_keys: set[ThumbCacheKey] = set()
_cache_validation_at: dict[ThumbCacheKey, float] = {}
_cache_touch_at: dict[str, float] = {}
_CACHE_VALIDATE_INTERVAL_SEC = 30.0
_CACHE_TOUCH_INTERVAL_SEC = 60.0
_inflight_lock = threading.Lock()
_inflight_crops: dict[ThumbCacheKey, threading.Event] = {}

# Foreground exact crops preempt episode-wide background encodes.
_foreground_crop_pending = threading.Event()

# One bounded durable writer replaces one daemon thread per cold crop. Queue
# entries carry immutable encoded bytes, so rotating live files cannot race.
_PERSIST_QUEUE_MAX = 64
_persist_lock = threading.Lock()
_persist_queue: deque[tuple[str, bytes, ThumbCacheKey]] = deque()
_persist_queued: set[ThumbCacheKey] = set()
_persist_worker: threading.Thread | None = None

# Lightweight cumulative timings exposed in diagnostics. Values are integer ms.
_latency_lock = threading.Lock()
_latency_stats: dict[str, int] = {}

# Shared local temp copies of sprite JPGs (thread-safe, source fingerprinted).
_prepared_temp_tiles: dict[str, tuple[str, float, int]] = {}
_prepared_temp_lock = threading.Lock()
_tile_copy_locks: dict[str, threading.Lock] = {}
_tile_copy_locks_guard = threading.Lock()
# File names of the copies that belong to the video that is playing.
_tiles_in_use: frozenset[str] = frozenset()
_tiles_in_use_lock = threading.Lock()

# Short-lived tile stat cache to avoid repeated VFS stats during prefetch/scrub.
_tile_fingerprint_cache: dict[str, tuple[float, int, float]] = {}
_TILE_FP_TTL_SEC = 60.0
_JPEG_SOF_SCAN_MAX = 1024 * 1024

# Keep fully-decoded sprite tiles in RAM so same-tile scrub/prefetch does not
# re-decode the JPG for every cell. During playback the cap is the user setting
# (and never more than this file's tile count).
# ~16.5 MiB/tile for default Jellyfin 320@10x10 (3200x1800 RGB).
_DECODED_TILE_DEFAULT_MAX = 8
_DECODED_TILE_HARD_MAX = 48
# Backward-compatible alias for the idle/default cap (tests and callers).
_DECODED_TILE_MAX = _DECODED_TILE_DEFAULT_MAX
_decoded_tile_max = _DECODED_TILE_DEFAULT_MAX
_decoded_tile_lock = threading.Lock()
# source_path -> (mtime, size, PIL Image)
_decoded_tiles: dict[str, tuple[float, int, object]] = {}
_decoded_tile_order: list[str] = []
_cache_stats = {"decoded_hits": 0, "decoded_misses": 0}

# Cropped-cell JPEG bytes in RAM so scrubbing can skip re-encode.
_crop_ram_lock = threading.Lock()
_crop_ram: OrderedDict[ThumbCacheKey, bytes] = OrderedDict()
_crop_ram_bytes = 0

# Monotonic live preview JPEGs (capped to _LIVE_SLOT_COUNT files on disk) so
# Kodi never reuses a cached texture path from an earlier scrub or video, while
# the durable cache copy is written asynchronously.
_LIVE_SLOT_COUNT = 12
_live_seq = 0
_live_session_tag = f"{int(time.time()) & 0xFFFF:04x}"
_live_ring: deque[str] = deque()
_live_slot_lock = threading.Lock()
_live_preview_by_key: dict[ThumbCacheKey, str] = {}
_live_preview_lock = threading.Lock()


def _live_dir() -> str:
    return os.path.join(TEMP_DIR, "live")


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay] {redact_addresses(message)}", level)


def _record_latency(stage: str, started: float) -> None:
    elapsed_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
    with _latency_lock:
        count_key = f"{stage}_count"
        total_key = f"{stage}_ms_total"
        max_key = f"{stage}_ms_max"
        _latency_stats[count_key] = _latency_stats.get(count_key, 0) + 1
        _latency_stats[total_key] = _latency_stats.get(total_key, 0) + elapsed_ms
        _latency_stats[max_key] = max(
            _latency_stats.get(max_key, 0), elapsed_ms
        )


def _record_counter(name: str) -> None:
    with _latency_lock:
        _latency_stats[name] = _latency_stats.get(name, 0) + 1


def set_foreground_crop_pending(pending: bool) -> None:
    """Tell episode pre-crop to yield to the visible exact-thumb request."""
    if pending:
        _foreground_crop_pending.set()
    else:
        _foreground_crop_pending.clear()


def foreground_crop_pending() -> bool:
    return _foreground_crop_pending.is_set()


def record_preview_latency(started: float) -> None:
    """Record request-to-publish latency for the exact visible thumbnail."""
    if started > 0:
        _record_latency("preview_publish", started)


def _ensure_dir(path: str) -> None:
    if not xbmcvfs.exists(path):
        xbmcvfs.mkdirs(path)


def _read_local_or_vfs_bytes(path: str, max_bytes: int | None = None) -> bytes:
    """Read a local file with OS I/O, falling back to xbmcvfs."""
    if path and "://" not in path:
        try:
            with open(path, "rb") as handle:
                if max_bytes is None:
                    return handle.read()
                return handle.read(max_bytes)
        except OSError:
            pass
    return _read_file_bytes(path, max_bytes=max_bytes)


def _read_file_bytes(path: str, max_bytes: int | None = None) -> bytes:
    try:
        handle = xbmcvfs.File(path, "rb")
    except (OSError, RuntimeError, ValueError):
        return b""

    data = bytearray()
    try:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("latin-1", errors="ignore")
            data.extend(chunk)
            if max_bytes is not None and len(data) >= max_bytes:
                break
    except (OSError, RuntimeError, ValueError):
        return b""
    finally:
        try:
            handle.close()
        except (OSError, RuntimeError, ValueError):
            pass

    if max_bytes is not None and len(data) > max_bytes:
        return bytes(data[:max_bytes])
    return bytes(data)


def _write_file_bytes(path: str, payload: bytes) -> bool:
    handle = None
    try:
        handle = xbmcvfs.File(path, "wb")
        handle.write(payload)
        return True
    except (OSError, RuntimeError, ValueError):
        return False
    finally:
        if handle is not None:
            try:
                handle.close()
            except (OSError, RuntimeError, ValueError):
                pass


def _file_size(path: str) -> int:
    try:
        stat_obj = xbmcvfs.Stat(path)
        value = getattr(stat_obj, "st_size", None)
        if callable(value):
            return int(value())
        if value is not None:
            return int(value)
        value = getattr(stat_obj, "size", None)
        if callable(value):
            return int(value())
        if value is not None:
            return int(value)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    return 0


def _has_file_content(path: str) -> bool:
    local = _local_path(path)
    if local:
        try:
            return os.path.isfile(local) and os.path.getsize(local) > 0
        except OSError:
            pass
    return bool(xbmcvfs.exists(path) and _file_size(path) > 0)


def _touch_cached_file(path: str) -> None:
    now = time.monotonic()
    last = _cache_touch_at.get(path)
    if last is not None and now - last < _CACHE_TOUCH_INTERVAL_SEC:
        return
    _cache_touch_at[path] = now
    local = _local_path(path)
    if not local or not os.path.exists(local):
        return
    try:
        os.utime(local, None)
    except OSError:
        pass


def _jpg_files_oldest_first(directory: str) -> list[tuple[float, int, str]]:
    """(mtime, size, path) of the JPEG files in a folder, not in its subfolders."""
    local_dir = _local_path(directory)
    if not local_dir or not os.path.isdir(local_dir):
        return []

    entries: list[tuple[float, int, str]] = []
    try:
        names = os.listdir(local_dir)
    except OSError:
        return []

    for name in names:
        if not name.endswith(".jpg"):
            continue
        path = os.path.join(local_dir, name)
        try:
            stat = os.stat(path)
            entries.append((stat.st_mtime, stat.st_size, path))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0])
    return entries


def prune_thumb_cache(max_mb: int) -> int:
    """Drop oldest cached thumbs until total size is under max_mb. 0 = unlimited."""
    if max_mb <= 0:
        return 0

    entries = _jpg_files_oldest_first(CACHE_DIR)
    total = sum(size for _, size, _ in entries)
    limit = max_mb * 1024 * 1024
    removed = 0
    while entries and total > limit:
        _, size, path = entries.pop(0)
        try:
            os.remove(path)
            total -= size
            removed += 1
        except OSError:
            continue
    if removed:
        _clear_memory_cache_index()
    return removed


def set_tiles_in_use(tile_paths) -> None:
    """Name the tiles of the video that is playing; their copies are not removed."""
    global _tiles_in_use
    names = frozenset(f"{_temp_digest(path)}.jpg" for path in tile_paths)
    with _tiles_in_use_lock:
        _tiles_in_use = names


def end_tile_copy_session() -> None:
    """Forget the tiles of the last video, so the next one checks its originals again."""
    set_tiles_in_use(())
    with _prepared_temp_lock:
        _prepared_temp_tiles.clear()
    _tile_fingerprint_cache.clear()


def _remove_tile_copy(path: str, mtime: float) -> bool:
    """Remove one tile copy, unless it is in use or was used since it was listed."""
    name = os.path.basename(path)
    # No lock for this tile means nothing asked for it yet; holding the guard keeps
    # it that way. A lock that is taken means it is being copied right now.
    with _tile_copy_locks_guard, _tiles_in_use_lock:
        lock = _tile_copy_locks.get(os.path.splitext(name)[0])
        if name in _tiles_in_use:
            return False
        if lock is not None and not lock.acquire(blocking=False):
            return False
        try:
            if os.stat(path).st_mtime != mtime:
                return False
            os.remove(path)
            return True
        except OSError:
            return False
        finally:
            if lock is not None:
                lock.release()


def prune_tile_copies(max_mb: int) -> int:
    """Drop the tile copies used longest ago until the rest fits. 0 = unlimited."""
    if max_mb <= 0:
        return 0

    entries = _jpg_files_oldest_first(TEMP_DIR)
    total = sum(size for _, size, _ in entries)
    limit = max_mb * 1024 * 1024
    removed: set[str] = set()
    freed = 0
    for mtime, size, path in entries:
        if total - freed <= limit:
            break
        if _remove_tile_copy(path, mtime):
            removed.add(os.path.basename(path))
            freed += size
    if removed:
        with _prepared_temp_lock:
            for tile_path, (local, _, _) in list(_prepared_temp_tiles.items()):
                if os.path.basename(local) in removed:
                    del _prepared_temp_tiles[tile_path]
        _log(
            f"Removed {len(removed)} old tile copy(ies), {freed // (1024 * 1024)} MB; "
            f"{(total - freed) // (1024 * 1024)} MB left (limit {max_mb} MB)"
        )
    return len(removed)


def _clear_memory_cache_index() -> None:
    _memory_cache_keys.clear()
    _cache_validation_at.clear()
    _cache_touch_at.clear()
    _tile_fingerprint_cache.clear()
    clear_decoded_tile_cache()


def clear_decoded_tile_cache() -> None:
    """Drop in-memory decoded sprite images (Pillow)."""
    with _decoded_tile_lock:
        _decoded_tiles.clear()
        _decoded_tile_order.clear()


def clear_crop_ram_cache() -> None:
    """Drop in-memory cropped preview JPEG bytes."""
    global _crop_ram_bytes
    with _crop_ram_lock:
        _crop_ram.clear()
        _crop_ram_bytes = 0


def _crop_ram_limit_bytes() -> int:
    try:
        from prefetch_settings import read_prefetch_settings

        megabytes = int(read_prefetch_settings().crop_ram_max_mb)
        return max(0, megabytes) * 1024 * 1024
    except (ImportError, TypeError, ValueError, AttributeError, RuntimeError):
        return 0


def remember_crop_jpeg(key: ThumbCacheKey, data: bytes) -> None:
    """Store encoded JPEG bytes for a cropped cell, respecting the RAM cap."""
    global _crop_ram_bytes
    if not data:
        return
    limit = _crop_ram_limit_bytes()
    if limit <= 0:
        return
    with _crop_ram_lock:
        previous = _crop_ram.pop(key, None)
        if previous is not None:
            _crop_ram_bytes = max(0, _crop_ram_bytes - len(previous))
        _crop_ram[key] = data
        _crop_ram_bytes += len(data)
        while _crop_ram and _crop_ram_bytes > limit:
            _, evicted = _crop_ram.popitem(last=False)
            _crop_ram_bytes = max(0, _crop_ram_bytes - len(evicted))


def crop_ram_has(key: ThumbCacheKey) -> bool:
    with _crop_ram_lock:
        return key in _crop_ram


def get_crop_ram_jpeg(key: ThumbCacheKey) -> bytes | None:
    with _crop_ram_lock:
        data = _crop_ram.get(key)
        if data is None:
            return None
        _crop_ram.move_to_end(key)
        return data


def materialize_crop_ram(key: ThumbCacheKey) -> str | None:
    """Write a RAM-cached JPEG to a live preview path, or None if missing."""
    data = get_crop_ram_jpeg(key)
    if not data:
        return None
    live_path = _next_live_preview_path()
    started = time.perf_counter()
    if not _write_file_bytes(live_path, data):
        return None
    _record_latency("ram_materialize", started)
    _record_counter("ram_cache_hits")
    _remember_live_preview(key, live_path)
    return live_path


def begin_decoded_tile_session(
    tile_count: int, ram_max: int | None = None
) -> None:
    """Pin decoded sprites for the current file up to the user RAM cap."""
    global _decoded_tile_max
    if ram_max is None:
        try:
            from prefetch_settings import read_prefetch_settings

            ram_max = read_prefetch_settings().decoded_tile_ram_max
        except (ImportError, TypeError, ValueError, AttributeError, RuntimeError):
            ram_max = _DECODED_TILE_HARD_MAX
    try:
        allowed = max(0, min(int(ram_max), _DECODED_TILE_HARD_MAX))
    except (TypeError, ValueError):
        allowed = _DECODED_TILE_HARD_MAX
    count = max(0, int(tile_count))
    if allowed <= 0 or count <= 0:
        _decoded_tile_max = 0
        return
    _decoded_tile_max = min(count, allowed)


def end_decoded_tile_session() -> None:
    """Release the playback pin and drop decoded sprites when the file stops."""
    global _decoded_tile_max
    _decoded_tile_max = _DECODED_TILE_DEFAULT_MAX
    clear_decoded_tile_cache()
    clear_crop_ram_cache()


def decoded_tile_capacity() -> int:
    return _decoded_tile_max


def warm_decoded_tile(tile_path: str) -> bool:
    """Copy a sprite locally and decode it into RAM without cropping a cell."""
    if not tile_path:
        return False
    if not ensure_pillow_loaded():
        return False
    source = temp_tile_copy(tile_path)
    if not source:
        _log(f"Could not copy sprite tile locally for warm: {tile_path}", xbmc.LOGWARNING)
        return False
    try:
        mtime, size = _source_fingerprint(tile_path)
        _get_decoded_tile_image(source, mtime, size)
        return True
    except (OSError, ValueError) as exc:
        _log(f"Sprite warm decode failed for {tile_path}: {exc}", xbmc.LOGWARNING)
        return False


def _next_live_preview_path() -> str:
    """Return a unique live JPEG path under special://temp and prune old slots.

    Using monotonic filenames instead of reusing ``preview_0..5.jpg`` prevents
    Kodi's texture manager from displaying stale GPU-cached frames from earlier
    scrubs or videos while still keeping at most ``_LIVE_SLOT_COUNT`` files on
    disk.
    """
    global _live_seq
    live_root = _live_dir()
    try:
        os.makedirs(live_root, exist_ok=True)
    except OSError:
        _ensure_dir(live_root)
    expired: list[str] = []
    with _live_slot_lock:
        seq = _live_seq
        _live_seq += 1
        path = os.path.join(live_root, f"preview_{_live_session_tag}_{seq}.jpg")
        _live_ring.append(path)
        while len(_live_ring) > _LIVE_SLOT_COUNT:
            expired.append(_live_ring.popleft())
    if expired:
        expired_set = set(expired)
        with _live_preview_lock:
            stale_keys = [
                k for k, v in _live_preview_by_key.items() if v in expired_set
            ]
            for k in stale_keys:
                _live_preview_by_key.pop(k, None)
        for old_path in expired:
            try:
                os.remove(old_path)
            except OSError:
                pass
    return path


def _remember_live_preview(key: ThumbCacheKey, live_path: str) -> None:
    with _live_preview_lock:
        _live_preview_by_key[key] = live_path


def _forget_live_preview(key: ThumbCacheKey) -> None:
    with _live_preview_lock:
        _live_preview_by_key.pop(key, None)


def _live_preview_for_key(key: ThumbCacheKey) -> str | None:
    with _live_preview_lock:
        path = _live_preview_by_key.get(key)
    if path and _has_file_content(path):
        return path
    return None


def _write_jpeg_bytes_atomic(output_path: str, data: bytes) -> bool:
    output_local = _local_path(output_path)
    if not output_local or not data:
        return False
    temporary = f"{output_local}.tmp"
    started = time.perf_counter()
    try:
        os.makedirs(os.path.dirname(output_local), exist_ok=True)
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, output_local)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        _log(f"Durable JPEG write failed for {output_path}: {exc}", xbmc.LOGWARNING)
        return False
    _record_latency("durable_write", started)
    return _has_file_content(output_path)


def _ensure_persist_worker() -> None:
    global _persist_worker
    with _persist_lock:
        if _persist_worker is not None and _persist_worker.is_alive():
            return
        _persist_worker = threading.Thread(
            target=_run_persist_queue,
            daemon=True,
            name="trickplay-cache-persist",
        )
        _persist_worker.start()


def _enqueue_durable_jpeg(
    durable_path: str, data: bytes, key: ThumbCacheKey
) -> None:
    if not durable_path or not data:
        return
    with _persist_lock:
        if key in _persist_queued:
            return
        if len(_persist_queue) >= _PERSIST_QUEUE_MAX:
            _old_path, _old_data, old_key = _persist_queue.popleft()
            _persist_queued.discard(old_key)
            _forget_live_preview(old_key)
            _record_counter("persist_queue_drops")
        _persist_queue.append((durable_path, data, key))
        _persist_queued.add(key)
        depth = len(_persist_queue)
    with _latency_lock:
        _latency_stats["persist_queue_depth_max"] = max(
            _latency_stats.get("persist_queue_depth_max", 0), depth
        )
    _ensure_persist_worker()


def _run_persist_queue() -> None:
    global _persist_worker
    while True:
        with _persist_lock:
            if not _persist_queue:
                _persist_worker = None
                return
            durable_path, data, key = _persist_queue.popleft()
            _persist_queued.discard(key)
        if _has_file_content(durable_path) or _write_jpeg_bytes_atomic(
            durable_path, data
        ):
            _mark_thumb_cached(key, durable_path)
            _forget_live_preview(key)
            try:
                from prefetch_settings import read_prefetch_settings

                maybe_prune_thumb_cache(read_prefetch_settings().cache_max_mb)
            except ImportError:  # pragma: no cover
                pass


@dataclass(frozen=True)
class PreviewCacheClearResult:
    thumb_files: int = 0
    thumb_bytes: int = 0
    tile_files: int = 0
    tile_bytes: int = 0

    @property
    def total_files(self) -> int:
        return self.thumb_files + self.tile_files

    @property
    def total_bytes(self) -> int:
        return self.thumb_bytes + self.tile_bytes


def _delete_jpg_files(directory: str, *, top_level_only: bool = False) -> tuple[int, int]:
    """Delete ``*.jpg`` files under ``directory``. Returns (count, bytes)."""
    local_dir = _local_path(directory)
    if not local_dir or not os.path.isdir(local_dir):
        return 0, 0

    removed = 0
    total_bytes = 0
    try:
        names = os.listdir(local_dir)
    except OSError:
        return 0, 0

    for name in names:
        path = os.path.join(local_dir, name)
        if top_level_only and os.path.isdir(path):
            continue
        if not name.lower().endswith(".jpg"):
            continue
        if not os.path.isfile(path):
            continue
        try:
            size = os.path.getsize(path)
            os.remove(path)
            removed += 1
            total_bytes += size
        except OSError:
            continue
    return removed, total_bytes


def clear_preview_cache() -> PreviewCacheClearResult:
    """Delete cropped preview thumbs and local sprite tile copies; clear memory indexes.

    Does not remove media ``.trickplay`` sidecars or generator workdirs
    (``generate/`` / ``dovi/`` under temp).
    """
    global _estimated_cache_bytes, _estimate_valid, _crops_since_prune

    thumb_files, thumb_bytes = _delete_jpg_files(CACHE_DIR)
    # Tile copies live as top-level hash.jpg files next to generate/dovi subdirs.
    tile_files, tile_bytes = _delete_jpg_files(TEMP_DIR, top_level_only=True)

    _clear_memory_cache_index()
    clear_crop_ram_cache()
    _cache_stats["decoded_hits"] = 0
    _cache_stats["decoded_misses"] = 0
    with _latency_lock:
        _latency_stats.clear()
    with _prepared_temp_lock:
        _prepared_temp_tiles.clear()
    with _live_preview_lock:
        _live_preview_by_key.clear()
    with _persist_lock:
        _persist_queue.clear()
        _persist_queued.clear()
    set_foreground_crop_pending(False)
    live_files, live_bytes = _delete_jpg_files(_live_dir(), top_level_only=True)
    tile_files += live_files
    tile_bytes += live_bytes
    _estimated_cache_bytes = 0
    _estimate_valid = True
    _crops_since_prune = 0

    result = PreviewCacheClearResult(
        thumb_files=thumb_files,
        thumb_bytes=thumb_bytes,
        tile_files=tile_files,
        tile_bytes=tile_bytes,
    )
    _log(
        f"Cleared preview cache: {thumb_files} thumb(s) / {thumb_bytes} B, "
        f"{tile_files} tile copy(ies) / {tile_bytes} B"
    )
    return result


def _remember_decoded_tile(source_path: str, mtime: float, size: int, image: object) -> None:
    if _decoded_tile_max <= 0:
        return
    with _decoded_tile_lock:
        if source_path in _decoded_tile_order:
            _decoded_tile_order.remove(source_path)
        _decoded_tiles[source_path] = (mtime, size, image)
        _decoded_tile_order.append(source_path)
        while len(_decoded_tile_order) > _decoded_tile_max:
            evicted = _decoded_tile_order.pop(0)
            _decoded_tiles.pop(evicted, None)


def _get_decoded_tile_image(source_path: str, mtime: float, size: int):
    """Return a fully-loaded PIL Image for ``source_path``, reusing RAM when possible."""
    with _decoded_tile_lock:
        entry = _decoded_tiles.get(source_path)
        if entry is not None:
            cached_mtime, cached_size, image = entry
            if cached_mtime == mtime and cached_size == size and image is not None:
                if source_path in _decoded_tile_order:
                    _decoded_tile_order.remove(source_path)
                    _decoded_tile_order.append(source_path)
                _cache_stats["decoded_hits"] += 1
                return image
            _decoded_tiles.pop(source_path, None)
            if source_path in _decoded_tile_order:
                _decoded_tile_order.remove(source_path)

    _cache_stats["decoded_misses"] += 1
    from PIL import Image

    started = time.perf_counter()
    with Image.open(source_path) as opened:
        # Force full decode and detach from the file handle before caching.
        image = opened.convert("RGB") if opened.mode not in ("RGB", "L") else opened.copy()
        image.load()
    _record_latency("decode", started)

    _remember_decoded_tile(source_path, mtime, size, image)
    return image


def preview_cache_stats() -> dict[str, int]:
    """Return lightweight cache counters for diagnostics."""
    with _decoded_tile_lock:
        decoded_entries = len(_decoded_tiles)
        decoded_capacity = _decoded_tile_max
        hits = _cache_stats["decoded_hits"]
        misses = _cache_stats["decoded_misses"]
    with _crop_ram_lock:
        crop_entries = len(_crop_ram)
        crop_bytes = _crop_ram_bytes
    with _latency_lock:
        timings = dict(_latency_stats)
    for key, count in list(timings.items()):
        if not key.endswith("_count") or count <= 0:
            continue
        stage = key[: -len("_count")]
        total = timings.get(f"{stage}_ms_total", 0)
        timings[f"{stage}_ms_avg"] = int(round(total / count))
    return {
        "decoded_hits": hits,
        "decoded_misses": misses,
        "decoded_entries": decoded_entries,
        "decoded_capacity": decoded_capacity,
        "crop_ram_entries": crop_entries,
        "crop_ram_bytes": crop_bytes,
        "crop_ram_limit_bytes": _crop_ram_limit_bytes(),
        **timings,
    }


def _cache_tile_fingerprint(tile_path: str, mtime: float, size: int) -> None:
    _tile_fingerprint_cache[tile_path] = (mtime, size, time.monotonic())


def _tile_fingerprint(tile_path: str) -> tuple[float, int]:
    now = time.monotonic()
    entry = _tile_fingerprint_cache.get(tile_path)
    if entry is not None:
        mtime, size, cached_at = entry
        if now - cached_at < _TILE_FP_TTL_SEC:
            return mtime, size
    mtime, size = _source_fingerprint(tile_path)
    _cache_tile_fingerprint(tile_path, mtime, size)
    return mtime, size


def thumb_cache_key(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
) -> ThumbCacheKey:
    mtime, size = _tile_fingerprint(tile_path)
    return (tile_path, col, row, thumb_w, thumb_h, mtime, size)


def _mark_thumb_cached(key: ThumbCacheKey, cached_path: str) -> None:
    _memory_cache_keys.add(key)
    _cache_validation_at[key] = time.monotonic()
    note_thumb_cache_write(cached_path)


def _refresh_cache_size_estimate() -> int:
    """Scan cache dir and refresh the in-memory size estimate."""
    global _estimated_cache_bytes, _estimate_valid

    local_dir = _local_path(CACHE_DIR)
    if not local_dir or not os.path.isdir(local_dir):
        _estimated_cache_bytes = 0
        _estimate_valid = True
        return 0

    total = 0
    try:
        names = os.listdir(local_dir)
    except OSError:
        _estimated_cache_bytes = 0
        _estimate_valid = True
        return 0

    for name in names:
        if not name.endswith(".jpg"):
            continue
        path = os.path.join(local_dir, name)
        try:
            total += os.path.getsize(path)
        except OSError:
            continue

    _estimated_cache_bytes = total
    _estimate_valid = True
    return total


def note_thumb_cache_write(path: str) -> None:
    """Record a new cached thumb; used to debounce LRU pruning."""
    global _crops_since_prune, _estimated_cache_bytes, _estimate_valid

    _crops_since_prune += 1
    if not _estimate_valid:
        return
    _estimated_cache_bytes += _file_size(path)


def maybe_prune_thumb_cache(max_mb: int) -> int:
    """Prune only when enough crops elapsed, time passed, or estimate exceeds limit."""
    global _crops_since_prune, _last_prune_at

    if max_mb <= 0 or _crops_since_prune <= 0:
        return 0

    limit = max_mb * 1024 * 1024
    now = time.monotonic()

    if not _estimate_valid:
        _refresh_cache_size_estimate()

    over_limit = _estimated_cache_bytes > limit
    batch_ready = _crops_since_prune >= _PRUNE_CROP_BATCH
    interval_elapsed = now - _last_prune_at >= _PRUNE_MIN_INTERVAL_SEC

    if not over_limit and not batch_ready and not interval_elapsed:
        return 0

    removed = prune_thumb_cache(max_mb)
    _crops_since_prune = 0
    _last_prune_at = now
    _refresh_cache_size_estimate()
    return removed


def cell_crop_rect(
    col: int,
    row: int,
    cell_w: int,
    cell_h: int,
) -> tuple[int, int, int, int]:
    """Return (left, top, width, height) for one cell in a row-major 10x10 grid."""
    return col * cell_w, row * cell_h, cell_w, cell_h


def cache_path_for_thumb(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
) -> str:
    mtime, size = _tile_fingerprint(tile_path)
    digest = hashlib.sha1(
        f"{CACHE_VERSION}|{tile_path}|{col}|{row}|{thumb_w}|{thumb_h}|{mtime}|{size}".encode(
            "utf-8", errors="ignore"
        )
    ).hexdigest()
    return os.path.join(CACHE_DIR, f"{digest}.jpg")


def _legacy_cache_path_for_thumb(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
) -> str:
    digest = hashlib.sha1(
        f"{CACHE_VERSION}|{tile_path}|{col}|{row}|{thumb_w}|{thumb_h}".encode(
            "utf-8", errors="ignore"
        )
    ).hexdigest()
    return os.path.join(CACHE_DIR, f"{digest}.jpg")


def _migrate_cache_file(source_path: str, dest_path: str) -> bool:
    if not _has_file_content(source_path):
        return False
    if _has_file_content(dest_path):
        return True
    local_src = _local_path(source_path)
    local_dest = _local_path(dest_path)
    if not local_src or not local_dest:
        return False
    try:
        os.makedirs(os.path.dirname(local_dest), exist_ok=True)
        shutil.copy2(local_src, local_dest)
    except OSError:
        return False
    return _has_file_content(dest_path)


def _source_newer_than_cache(tile_path: str, cache_path: str) -> bool:
    src_mtime, _ = _source_fingerprint(tile_path)
    if src_mtime <= 0:
        return False
    local = _local_path(cache_path)
    if not local:
        return False
    try:
        cache_mtime = os.path.getmtime(local)
    except OSError:
        return False
    return src_mtime > cache_mtime + 1.0


def get_cached_thumb_path(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
) -> str | None:
    if not tile_path or thumb_w <= 0 or thumb_h <= 0:
        return None

    key = thumb_cache_key(tile_path, col, row, thumb_w, thumb_h)
    cached = cache_path_for_thumb(tile_path, col, row, thumb_w, thumb_h)

    if key in _memory_cache_keys:
        now = time.monotonic()
        last_validated = _cache_validation_at.get(key, 0.0)
        if now - last_validated < _CACHE_VALIDATE_INTERVAL_SEC:
            _record_counter("disk_cache_hits")
            _touch_cached_file(cached)
            return cached
        if _has_file_content(cached):
            _cache_validation_at[key] = now
            _record_counter("disk_cache_hits")
            _touch_cached_file(cached)
            return cached
        _memory_cache_keys.discard(key)
        _cache_validation_at.pop(key, None)

    if _has_file_content(cached):
        _memory_cache_keys.add(key)
        _cache_validation_at[key] = time.monotonic()
        _record_counter("disk_cache_hits")
        _touch_cached_file(cached)
        return cached

    live = _live_preview_for_key(key)
    if live:
        _record_counter("live_cache_hits")
        return live

    legacy = _legacy_cache_path_for_thumb(tile_path, col, row, thumb_w, thumb_h)
    if _has_file_content(legacy) and not _source_newer_than_cache(tile_path, legacy):
        if _migrate_cache_file(legacy, cached):
            _memory_cache_keys.add(key)
            _cache_validation_at[key] = time.monotonic()
            _touch_cached_file(cached)
            return cached
        _touch_cached_file(legacy)
        return legacy
    _record_counter("cache_misses")
    return None


def get_ready_thumb_path(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
) -> str | None:
    """Return a displayable JPEG path from disk, live rotation, or RAM."""
    if tile_path and tile_path.lower().endswith(".bif"):
        key = thumb_cache_key(tile_path, col, row, thumb_w, thumb_h)
        live = _live_preview_for_key(key)
        if live:
            return live
        from bif_format import bif_is_warm, read_bif_frame_bytes

        if bif_is_warm(tile_path):
            data = read_bif_frame_bytes(tile_path, col)
            if data:
                live_path = _next_live_preview_path()
                if _write_jpeg_bytes(live_path, data):
                    _remember_live_preview(key, live_path)
                    return live_path
    cached = get_cached_thumb_path(tile_path, col, row, thumb_w, thumb_h)
    if cached:
        return cached
    key = thumb_cache_key(tile_path, col, row, thumb_w, thumb_h)
    return materialize_crop_ram(key)


def has_prepared_temp_copy(tile_path: str) -> bool:
    """True when this sprite was already copied to local temp this session."""
    if not tile_path:
        return False
    with _prepared_temp_lock:
        return tile_path in _prepared_temp_tiles


def _temp_digest(tile_path: str) -> str:
    return hashlib.sha1(tile_path.encode("utf-8", errors="ignore")).hexdigest()


def _copy_is_current(local: str, mtime: float, size: int) -> bool:
    """False when the original has changed since this copy was made or last used."""
    if mtime <= 0 and size <= 0:
        return True  # the original cannot be read; the copy is all there is
    try:
        copy = os.stat(local)
    except OSError:
        return False
    return (size <= 0 or copy.st_size == size) and mtime <= copy.st_mtime + 1.0


def temp_tile_copy(tile_path: str) -> str | None:
    """Copy a sprite JPG to local temp storage for reliable probing and cropping."""
    if not tile_path:
        return None

    _ensure_dir(TEMP_DIR)
    mtime, size = _source_fingerprint(tile_path)

    cached_local = _prepared_temp_hit(tile_path, mtime, size)
    if cached_local:
        _touch_cached_file(cached_local)
        return cached_local

    digest = _temp_digest(tile_path)
    temp_path = os.path.join(TEMP_DIR, f"{digest}.jpg")
    lock = _lock_for_temp_digest(digest)
    with lock:
        cached_local = _prepared_temp_hit(tile_path, mtime, size)
        if cached_local:
            return cached_local

        if _has_file_content(temp_path):
            local = _local_path(temp_path)
            if _copy_is_current(local, mtime, size):
                _touch_cached_file(local)
                _remember_prepared_temp(tile_path, local, mtime, size)
                return local
            try:
                os.remove(local)
            except OSError:
                pass  # still open somewhere; copying overwrites it

        if is_jellyfin_tile_url(tile_path):
            started = time.perf_counter()
            local = _local_path(temp_path)
            if not download_jellyfin_tile(tile_path, local):
                return None
            _record_latency("tile_copy", started)
            _remember_prepared_temp(tile_path, local, mtime, size)
            return local

        try:
            started = time.perf_counter()
            xbmcvfs.copy(tile_path, temp_path)
            if _has_file_content(temp_path):
                _record_latency("tile_copy", started)
                local = _local_path(temp_path)
                _remember_prepared_temp(tile_path, local, mtime, size)
                return local
        except (OSError, RuntimeError, ValueError):
            pass

        started = time.perf_counter()
        tile_bytes = _read_file_bytes(tile_path)
        if tile_bytes and _write_file_bytes(temp_path, tile_bytes):
            _record_latency("tile_copy", started)
            local = _local_path(temp_path)
            _remember_prepared_temp(tile_path, local, mtime, size)
            return local

    return None


def _source_fingerprint(tile_path: str) -> tuple[float, int]:
    """Return (mtime, size) for cache keys without re-STAT-ing NFS after a local copy."""
    with _prepared_temp_lock:
        prepared = _prepared_temp_tiles.get(tile_path)
    if prepared is not None:
        _local, mtime, size = prepared
        return mtime, size

    if is_jellyfin_tile_url(tile_path):
        # The address changes with the tiles; there is nothing to ask the server.
        return 0.0, 0

    try:
        stat_obj = xbmcvfs.Stat(tile_path)
        mtime = getattr(stat_obj, "st_mtime", None)
        if callable(mtime):
            mtime = mtime()
        size = getattr(stat_obj, "st_size", None)
        if callable(size):
            size = size()
        if size is None:
            size = getattr(stat_obj, "size", None)
            if callable(size):
                size = size()
        return float(mtime or 0.0), int(size or 0)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 0.0, 0


def _fingerprints_match(
    mtime: float,
    size: int,
    cached_mtime: float,
    cached_size: int,
) -> bool:
    if mtime <= 0 and size <= 0:
        return True
    return mtime == cached_mtime and size == cached_size


def _prepared_temp_hit(
    tile_path: str,
    mtime: float,
    size: int,
) -> str | None:
    with _prepared_temp_lock:
        entry = _prepared_temp_tiles.get(tile_path)
        if entry is None:
            return None
        local, cached_mtime, cached_size = entry
        if not _fingerprints_match(mtime, size, cached_mtime, cached_size):
            _prepared_temp_tiles.pop(tile_path, None)
            _tile_fingerprint_cache.pop(tile_path, None)
            return None

    if local and os.path.isfile(local) and os.path.getsize(local) > 0:
        return local

    with _prepared_temp_lock:
        _prepared_temp_tiles.pop(tile_path, None)
    return None


def _remember_prepared_temp(
    tile_path: str,
    local_path: str,
    mtime: float,
    size: int,
) -> None:
    with _prepared_temp_lock:
        _prepared_temp_tiles[tile_path] = (local_path, mtime, size)
    _cache_tile_fingerprint(tile_path, mtime, size)


def _lock_for_temp_digest(digest: str) -> threading.Lock:
    with _tile_copy_locks_guard:
        lock = _tile_copy_locks.get(digest)
        if lock is None:
            lock = threading.Lock()
            _tile_copy_locks[digest] = lock
        return lock


def _read_jpeg_dimensions_from_bytes(data: bytes) -> tuple[int, int]:
    if not data:
        return 0, 0

    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue

        marker = data[index + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = (data[index + 5] << 8) + data[index + 6]
            width = (data[index + 7] << 8) + data[index + 8]
            return width, height

        if marker in (0xD8, 0xD9):
            index += 2
            continue

        if index + 3 >= len(data):
            break
        segment_length = (data[index + 2] << 8) + data[index + 3]
        if segment_length < 2:
            break
        index += 2 + segment_length

    return 0, 0


def _resolve_ffmpeg_tools() -> tuple[str | None, str | None, dict[str, str]]:
    global _FFMPEG_BIN, _FFPROBE_BIN, _FFMPEG_ENV
    if _FFMPEG_BIN is not None:
        return _FFMPEG_BIN, _FFPROBE_BIN, _FFMPEG_ENV or os.environ.copy()

    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    custom_path = ""
    try:
        from generator_settings import read_generator_settings

        custom_path = read_generator_settings().ffmpeg_path
    except ImportError:
        pass

    ffmpeg, ffprobe, env = resolve_generator_ffmpeg_tools(custom_path)
    _FFMPEG_BIN = ffmpeg
    _FFPROBE_BIN = ffprobe
    _FFMPEG_ENV = env or os.environ.copy()
    if _FFMPEG_BIN:
        _log(f"Using ffmpeg at {_FFMPEG_BIN}")
    return _FFMPEG_BIN, _FFPROBE_BIN, _FFMPEG_ENV


def _probe_dimensions_with_ffprobe(local_path: str, env: dict[str, str]) -> tuple[int, int]:
    _, ffprobe, _ = _resolve_ffmpeg_tools()
    if not ffprobe:
        return 0, 0

    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        local_path,
    ]
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=env, **subprocess_hide_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return 0, 0

    if completed.returncode != 0:
        return 0, 0

    match = _PROBE_SIZE_RE.search((completed.stdout or "").strip())
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def _probe_dimensions_with_ffmpeg(local_path: str, env: dict[str, str]) -> tuple[int, int]:
    ffmpeg, _, _ = _resolve_ffmpeg_tools()
    if not ffmpeg:
        return 0, 0

    cmd = [ffmpeg, "-hide_banner", "-i", local_path]
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=env, **subprocess_hide_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return 0, 0

    match = _PROBE_SIZE_RE.search(completed.stderr or "")
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def probe_image_dimensions(tile_path: str, debug: bool = False) -> tuple[int, int]:
    """Read sprite JPG width and height, copying to local temp storage if needed."""
    local = temp_tile_copy(tile_path)
    if not local:
        _log(f"Could not copy tile for dimension probe: {tile_path}", xbmc.LOGWARNING)
        return 0, 0

    header = _read_local_or_vfs_bytes(local, max_bytes=_JPEG_SOF_SCAN_MAX)
    size = _read_jpeg_dimensions_from_bytes(header)
    if size != (0, 0):
        if debug:
            _log(f"Sprite dimensions {size[0]}x{size[1]} from JPEG header ({local})")
        return size

    _, _, env = _resolve_ffmpeg_tools()
    size = _probe_dimensions_with_ffprobe(local, env)
    if size != (0, 0):
        if debug:
            _log(f"Sprite dimensions {size[0]}x{size[1]} via ffprobe ({local})")
        return size

    size = _probe_dimensions_with_ffmpeg(local, env)
    if size != (0, 0):
        if debug:
            _log(f"Sprite dimensions {size[0]}x{size[1]} via ffmpeg ({local})")
        return size

    _log(f"Could not probe sprite dimensions for {tile_path}", xbmc.LOGWARNING)
    return 0, 0


def _jpeg_quality() -> int:
    try:
        from prefetch_settings import read_prefetch_settings

        return read_prefetch_settings().cache_jpeg_quality
    except ImportError:  # pragma: no cover
        return 90


def _crop_with_pillow(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
    output_path: str,
    debug: bool = False,
) -> bool:
    if not ensure_pillow_loaded():
        return False

    source = temp_tile_copy(tile_path)
    if not source:
        _log(f"Could not copy sprite tile locally for Pillow: {tile_path}", xbmc.LOGWARNING)
        return False

    output_local = _local_path(output_path)
    if not output_local:
        return False
    os.makedirs(os.path.dirname(output_local), exist_ok=True)

    left, top, crop_w, crop_h = cell_crop_rect(col, row, thumb_w, thumb_h)
    if debug:
        _log(
            f"Crop {crop_w}x{crop_h}:{left}:{top} from {os.path.basename(tile_path)} "
            f"cell ({col},{row})"
        )

    try:
        mtime, size = _source_fingerprint(tile_path)
        img = _get_decoded_tile_image(source, mtime, size)
        cropped = img.crop((left, top, left + crop_w, top + crop_h))
        cropped.save(
            output_local,
            "JPEG",
            quality=_jpeg_quality(),
            optimize=False,
            progressive=False,
        )
    except (OSError, ValueError) as exc:
        _log(f"Pillow crop failed for {tile_path} cell ({col},{row}): {exc}", xbmc.LOGWARNING)
        return False

    return _has_file_content(output_path)


def _crop_cell_from_decoded_tile(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
    debug: bool = False,
):
    """Decode (or reuse) sprite in RAM and return a cropped PIL Image, or None."""
    if not ensure_pillow_loaded():
        return None

    source = temp_tile_copy(tile_path)
    if not source:
        _log(f"Could not copy sprite tile locally for Pillow: {tile_path}", xbmc.LOGWARNING)
        return None

    left, top, crop_w, crop_h = cell_crop_rect(col, row, thumb_w, thumb_h)
    if debug:
        _log(
            f"Crop {crop_w}x{crop_h}:{left}:{top} from {os.path.basename(tile_path)} "
            f"cell ({col},{row})"
        )

    try:
        mtime, size = _source_fingerprint(tile_path)
        img = _get_decoded_tile_image(source, mtime, size)
        started = time.perf_counter()
        cropped = img.crop((left, top, left + crop_w, top + crop_h))
        _record_latency("cell_crop", started)
        return cropped
    except (OSError, ValueError) as exc:
        _log(f"Pillow crop failed for {tile_path} cell ({col},{row}): {exc}", xbmc.LOGWARNING)
        return None


def _encode_jpeg_bytes(image) -> bytes:
    started = time.perf_counter()
    buffer = BytesIO()
    image.save(
        buffer,
        "JPEG",
        quality=_jpeg_quality(),
        optimize=False,
        progressive=False,
    )
    data = buffer.getvalue()
    _record_latency("jpeg_encode", started)
    return data


def _write_jpeg_bytes(output_path: str, data: bytes) -> bool:
    output_local = _local_path(output_path)
    if not output_local or not data:
        return False
    started = time.perf_counter()
    try:
        os.makedirs(os.path.dirname(output_local), exist_ok=True)
        with open(output_local, "wb") as handle:
            handle.write(data)
    except OSError as exc:
        _log(f"JPEG save failed for {output_path}: {exc}", xbmc.LOGWARNING)
        return False
    _record_latency("jpeg_write", started)
    return _has_file_content(output_path)


def _save_jpeg(
    image, output_path: str, key: ThumbCacheKey | None = None
) -> bool:
    try:
        data = _encode_jpeg_bytes(image)
    except (OSError, ValueError) as exc:
        _log(f"JPEG encode failed for {output_path}: {exc}", xbmc.LOGWARNING)
        return False
    if key is not None:
        remember_crop_jpeg(key, data)
    return _write_jpeg_bytes(output_path, data)


def _crop_thumb_to_cache(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
    cached: str,
    debug: bool = False,
) -> bool:
    if debug:
        left, top, crop_w, crop_h = cell_crop_rect(col, row, thumb_w, thumb_h)
        _log(
            f"Crop {crop_w}x{crop_h}:{left}:{top} from {os.path.basename(tile_path)} "
            f"cell ({col},{row})"
        )
    return _crop_with_pillow(tile_path, col, row, thumb_w, thumb_h, cached, debug=debug)


def get_cropped_thumb_path(
    tile_path: str,
    col: int,
    row: int,
    thumb_w: int,
    thumb_h: int,
    debug: bool = False,
    should_abort: Callable[[], bool] | None = None,
) -> str | None:
    """Return a JPEG path for one sprite cell, or None if cropping failed.

    On cache miss: crop from the in-RAM decoded sprite, write a rotating live
    JPEG for immediate skin display, then persist the durable cache copy in a
    background thread. When ``should_abort`` becomes true before JPEG encode,
    the stale cell is dropped so the latest scrub target can run.
    """
    if not tile_path or thumb_w <= 0 or thumb_h <= 0:
        return None

    def _aborted() -> bool:
        return bool(should_abort and should_abort())

    if _aborted():
        return None

    _ensure_dir(CACHE_DIR)
    cached = get_cached_thumb_path(tile_path, col, row, thumb_w, thumb_h)
    if cached:
        return cached

    key = thumb_cache_key(tile_path, col, row, thumb_w, thumb_h)
    durable = cache_path_for_thumb(tile_path, col, row, thumb_w, thumb_h)

    with _inflight_lock:
        inflight = _inflight_crops.get(key)
        if inflight is not None:
            owner = False
            wait_event = inflight
        else:
            wait_event = threading.Event()
            _inflight_crops[key] = wait_event
            owner = True

    if not owner:
        wait_event.wait(_INFLIGHT_WAIT_SEC)
        return get_cached_thumb_path(tile_path, col, row, thumb_w, thumb_h)

    exact_started = time.perf_counter()
    result: str | None = None
    try:
        if _aborted():
            return None
        if tile_path.lower().endswith(".bif"):
            from bif_format import read_bif_frame_bytes

            data = read_bif_frame_bytes(tile_path, col)
            if _aborted():
                return None
            if data:
                remember_crop_jpeg(key, data)
                live_path = _next_live_preview_path()
                if _write_jpeg_bytes(live_path, data):
                    _remember_live_preview(key, live_path)
                    result = live_path
            return result
        cropped = _crop_cell_from_decoded_tile(
            tile_path, col, row, thumb_w, thumb_h, debug=debug
        )
        if _aborted():
            return None
        if cropped is None:
            if ensure_pillow_loaded():
                _log(
                    f"Pillow present but crop failed for {tile_path} cell ({col},{row})",
                    xbmc.LOGWARNING,
                )
            else:
                _log(
                    "Pillow is not available; use Install preview tools in add-on settings",
                    xbmc.LOGWARNING,
                )
        else:
            try:
                data = _encode_jpeg_bytes(cropped)
            except (OSError, ValueError) as exc:
                _log(f"JPEG encode failed for live preview: {exc}", xbmc.LOGWARNING)
                data = b""
            if data:
                remember_crop_jpeg(key, data)
            live_path = _next_live_preview_path()
            if data and _write_jpeg_bytes(live_path, data):
                _remember_live_preview(key, live_path)
                result = live_path
                _enqueue_durable_jpeg(durable, data, key)
            elif data and _write_jpeg_bytes_atomic(durable, data):
                # Live write failed; fall back to durable path only.
                _mark_thumb_cached(key, durable)
                try:
                    from prefetch_settings import read_prefetch_settings

                    maybe_prune_thumb_cache(read_prefetch_settings().cache_max_mb)
                except ImportError:  # pragma: no cover
                    pass
                result = durable
    finally:
        _record_latency("exact_crop", exact_started)
        with _inflight_lock:
            _inflight_crops.pop(key, None)
        wait_event.set()

    return result


def crop_tile_cells_batch(
    tile_path: str,
    cells: list[tuple[int, int, int, int]],
    debug: bool = False,
    *,
    chunk_size: int = 8,
    should_yield: Callable[[], bool] | None = None,
) -> int:
    """Crop many cells from one sprite tile in a single decode pass.

    Each cell is ``(col, row, thumb_w, thumb_h)``. Already-cached cells are
    skipped. Returns the number of newly written thumbs.
    """
    if not tile_path or not cells:
        return 0
    if not ensure_pillow_loaded():
        return 0

    _ensure_dir(CACHE_DIR)
    pending: list[tuple[int, int, int, int, str, ThumbCacheKey]] = []
    for col, row, thumb_w, thumb_h in cells:
        if thumb_w <= 0 or thumb_h <= 0:
            continue
        if get_cached_thumb_path(tile_path, col, row, thumb_w, thumb_h):
            continue
        key = thumb_cache_key(tile_path, col, row, thumb_w, thumb_h)
        cached = cache_path_for_thumb(tile_path, col, row, thumb_w, thumb_h)
        pending.append((col, row, thumb_w, thumb_h, cached, key))

    if not pending:
        return 0

    if debug:
        _log(
            f"Episode pre-crop {len(pending)} uncached cell(s) from "
            f"{os.path.basename(tile_path)}"
        )

    source = temp_tile_copy(tile_path)
    if not source:
        _log(f"Could not copy sprite tile locally for batch crop: {tile_path}", xbmc.LOGWARNING)
        return 0

    try:
        mtime, size = _source_fingerprint(tile_path)
        img = _get_decoded_tile_image(source, mtime, size)
    except (OSError, ValueError) as exc:
        _log(f"Batch tile decode failed for {tile_path}: {exc}", xbmc.LOGWARNING)
        return 0

    written = 0
    chunk_size = max(1, int(chunk_size))
    for pending_index, (col, row, thumb_w, thumb_h, cached, key) in enumerate(
        pending
    ):
        if pending_index % chunk_size == 0:
            if should_yield is not None and should_yield():
                _record_counter("precrop_yields")
                break
            if pending_index:
                # Give Kodi's exact-thumb worker a scheduling opportunity.
                time.sleep(0)
        output_local = _local_path(cached)
        if not output_local:
            continue
        try:
            os.makedirs(os.path.dirname(output_local), exist_ok=True)
            left, top, crop_w, crop_h = cell_crop_rect(col, row, thumb_w, thumb_h)
            if debug:
                _log(
                    f"Batch crop {crop_w}x{crop_h}:{left}:{top} from "
                    f"{os.path.basename(tile_path)} cell ({col},{row})"
                )
            started = time.perf_counter()
            cropped = img.crop((left, top, left + crop_w, top + crop_h))
            _record_latency("cell_crop", started)
            data = _encode_jpeg_bytes(cropped)
            remember_crop_jpeg(key, data)
            if not _write_jpeg_bytes(cached, data):
                continue
        except (OSError, ValueError) as exc:
            _log(
                f"Batch Pillow crop failed for {tile_path} cell ({col},{row}): {exc}",
                xbmc.LOGWARNING,
            )
            continue
        if _has_file_content(cached):
            _mark_thumb_cached(key, cached)
            written += 1

    if written:
        try:
            from prefetch_settings import read_prefetch_settings

            maybe_prune_thumb_cache(read_prefetch_settings().cache_max_mb)
        except ImportError:  # pragma: no cover
            pass
        if debug:
            _log(f"Batch cropped {written} cell(s) from {os.path.basename(tile_path)}")
    return written


def invalidate_playback_ffmpeg_cache() -> None:
    """Clear cached playback ffmpeg resolution (e.g. after generator install)."""
    global _FFMPEG_BIN, _FFPROBE_BIN, _FFMPEG_ENV
    _FFMPEG_BIN = None
    _FFPROBE_BIN = None
    _FFMPEG_ENV = None


def resolve_ffmpeg_tools() -> tuple[str | None, str | None, dict[str, str]]:
    """Public wrapper for ffmpeg/ffprobe binary resolution."""
    return _resolve_ffmpeg_tools()
