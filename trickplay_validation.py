"""Validate and repair Jellyfin trickplay sidecars."""

from __future__ import annotations

import io
import json
import math
import os
from dataclasses import dataclass
from typing import Callable

import xbmcvfs

from grid_settings import grid_tuple
from pillow_installer import ensure_pillow_loaded
from trickplay_generator import (
    GenerationResult,
    _thumb_count_for_duration,
    generate_trickplay_for_media,
    iter_library_videos,
    probe_video_duration_seconds,
    sidecar_dir_for_grid,
)
from trickplay_resolver import find_matching_sidecar_resolution
from vfs_paths import vfs_join


@dataclass(frozen=True)
class SidecarValidation:
    media_path: str
    sidecar_dir: str
    expected_tiles: int
    present_tiles: int
    missing_tiles: tuple[int, ...] = ()
    corrupt_tiles: tuple[int, ...] = ()
    wrong_dimension_tiles: tuple[int, ...] = ()
    reason: str = ""
    bif_path: str = ""
    bif_invalid: bool = False

    @property
    def valid(self) -> bool:
        return not (
            self.missing_tiles
            or self.corrupt_tiles
            or self.wrong_dimension_tiles
            or self.present_tiles != self.expected_tiles
            or self.bif_invalid
        )

    @property
    def repair_needed(self) -> bool:
        return not self.valid


@dataclass(frozen=True)
class ValidationReport:
    items: tuple[SidecarValidation, ...]
    cancelled: bool = False

    @property
    def invalid(self) -> tuple[SidecarValidation, ...]:
        return tuple(item for item in self.items if item.repair_needed)


def _read_image_size(path: str) -> tuple[int, int]:
    if not ensure_pillow_loaded():
        raise RuntimeError("Pillow is unavailable")
    from PIL import Image

    local = xbmcvfs.translatePath(path) if path.startswith("special://") else path
    if "://" not in local and os.path.isfile(local):
        with Image.open(local) as image:
            image.verify()
        with Image.open(local) as image:
            return image.size

    handle = xbmcvfs.File(path, "rb")
    try:
        data = handle.readBytes()
    finally:
        handle.close()
    with Image.open(io.BytesIO(data)) as image:
        image.verify()
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def _tile_paths(directory: str) -> dict[int, str]:
    try:
        entries = xbmcvfs.listdir(directory)
    except (OSError, RuntimeError):
        return {}
    files = entries[1] if isinstance(entries, (list, tuple)) and len(entries) == 2 else entries
    result: dict[int, str] = {}
    for name in files or []:
        text = str(name)
        stem, extension = os.path.splitext(text)
        if extension.lower() != ".jpg" or not stem.isdigit():
            continue
        result[int(stem)] = vfs_join(directory, text)
    return result


def _valid_cache_path(directory: str) -> str | None:
    if "://" in directory:
        return None
    return os.path.join(directory, "valid.json")


def _file_signatures(paths: dict[int, str]) -> dict[str, dict[str, int]]:
    signatures: dict[str, dict[str, int]] = {}
    for index, path in paths.items():
        try:
            stat = os.stat(path)
        except OSError:
            return {}
        signatures[str(index)] = {
            "size": int(stat.st_size),
            "mtime_ns": int(stat.st_mtime_ns),
        }
    return signatures


def _load_valid_cache(
    directory: str,
    *,
    tile_width: int,
    grid: str,
    interval_ms: int,
    duration: int,
    expected_tiles: int,
    paths: dict[int, str],
) -> bool:
    cache_path = _valid_cache_path(directory)
    if not cache_path:
        return False
    try:
        with open(cache_path, encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError, TypeError):
        return False
    return (
        cache.get("version") == 1
        and cache.get("tile_width") == tile_width
        and cache.get("grid") == grid
        and cache.get("interval_ms") == interval_ms
        and cache.get("duration") == duration
        and cache.get("expected_tiles") == expected_tiles
        and cache.get("files") == _file_signatures(paths)
    )


def _write_valid_cache(
    directory: str,
    *,
    tile_width: int,
    grid: str,
    interval_ms: int,
    duration: int,
    expected_tiles: int,
    paths: dict[int, str],
) -> None:
    cache_path = _valid_cache_path(directory)
    signatures = _file_signatures(paths)
    if not cache_path or not signatures:
        return
    try:
        with open(cache_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "tile_width": tile_width,
                    "grid": grid,
                    "interval_ms": interval_ms,
                    "duration": duration,
                    "expected_tiles": expected_tiles,
                    "files": signatures,
                },
                handle,
                indent=2,
            )
            handle.write("\n")
    except OSError:
        return


def validate_sidecar(
    media_path: str,
    *,
    tile_width: int,
    grid: str,
    interval_ms: int,
    debug: bool = False,
    output_format: str = "trickplay",
) -> SidecarValidation:
    from bif_format import find_bif_for_media

    fmt = (output_format or "trickplay").strip().lower()
    bif_path = find_bif_for_media(media_path, tile_width)
    bif_invalid = False
    bif_reason = ""
    bif_frames = 0
    if bif_path:
        bif_ok, bif_reason, bif_frames = validate_bif_file(bif_path)
        bif_invalid = not bif_ok
    elif fmt in ("bif", "both"):
        bif_invalid = True
        bif_reason = "missing .bif"

    if fmt == "bif":
        return SidecarValidation(
            media_path=media_path,
            sidecar_dir=bif_path or sidecar_dir_for_grid(media_path, tile_width, grid, interval_ms),
            expected_tiles=max(bif_frames, 1),
            present_tiles=bif_frames if not bif_invalid else 0,
            reason=bif_reason if bif_invalid else "valid .bif",
            bif_path=bif_path,
            bif_invalid=bif_invalid,
        )

    cols, rows = grid_tuple(grid)
    matching = find_matching_sidecar_resolution(
        media_path,
        tile_width,
        grid,
        interval_ms,
        debug=debug,
    )
    sidecar_dir = (
        matching.tiles_dir
        if matching is not None
        else sidecar_dir_for_grid(media_path, tile_width, grid, interval_ms)
    )
    duration = probe_video_duration_seconds(
        media_path,
        debug=debug,
    )
    thumb_count = _thumb_count_for_duration(
        duration, max(interval_ms / 1000.0, 0.001)
    )
    expected_tiles = max(1, math.ceil(thumb_count / (cols * rows)))
    paths = _tile_paths(sidecar_dir)
    if not bif_invalid and len(paths) == expected_tiles and _load_valid_cache(
        sidecar_dir,
        tile_width=tile_width,
        grid=grid,
        interval_ms=interval_ms,
        duration=duration,
        expected_tiles=expected_tiles,
        paths=paths,
    ):
        return SidecarValidation(
            media_path=media_path,
            sidecar_dir=sidecar_dir,
            expected_tiles=expected_tiles,
            present_tiles=len(paths),
            reason="validated cache",
            bif_path=bif_path,
            bif_invalid=False,
        )
    missing = tuple(index for index in range(expected_tiles) if index not in paths)
    corrupt: list[int] = []
    wrong_dimensions: list[int] = []
    expected_width = tile_width * cols
    observed_height = 0
    for index, path in sorted(paths.items()):
        try:
            width, height = _read_image_size(path)
        except (OSError, RuntimeError, ValueError):
            corrupt.append(index)
            continue
        if width != expected_width:
            wrong_dimensions.append(index)
        if observed_height == 0:
            observed_height = height
        elif height != observed_height:
            wrong_dimensions.append(index)

    reasons: list[str] = []
    if missing:
        reasons.append(f"missing tile(s): {','.join(map(str, missing))}")
    if corrupt:
        reasons.append(f"corrupt tile(s): {','.join(map(str, corrupt))}")
    if wrong_dimensions:
        reasons.append(
            f"wrong dimensions tile(s): {','.join(map(str, sorted(set(wrong_dimensions))))}"
        )
    if bif_invalid and bif_reason:
        reasons.append(bif_reason)
    result = SidecarValidation(
        media_path=media_path,
        sidecar_dir=sidecar_dir,
        expected_tiles=expected_tiles,
        present_tiles=len(paths),
        missing_tiles=missing,
        corrupt_tiles=tuple(corrupt),
        wrong_dimension_tiles=tuple(sorted(set(wrong_dimensions))),
        reason="; ".join(reasons),
        bif_path=bif_path,
        bif_invalid=bif_invalid,
    )
    if result.valid:
        _write_valid_cache(
            sidecar_dir,
            tile_width=tile_width,
            grid=grid,
            interval_ms=interval_ms,
            duration=duration,
            expected_tiles=expected_tiles,
            paths=paths,
        )
    else:
        cache_path = _valid_cache_path(sidecar_dir)
        if cache_path:
            try:
                os.remove(cache_path)
            except OSError:
                pass
    return result


def validate_bif_file(bif_path: str) -> tuple[bool, str, int]:
    """Verify a .bif archive's header, index, and first/last JPEG frames."""
    from bif_format import parse_bif_index, read_bif_frame_bytes

    index = parse_bif_index(bif_path, preload_ram=False)
    if index is None or index.frame_count <= 0:
        return False, "invalid or empty .bif header/index", 0

    check_indices = (
        (0,) if index.frame_count == 1 else (0, index.frame_count - 1)
    )
    use_pillow = ensure_pillow_loaded()
    for frame_idx in check_indices:
        raw = read_bif_frame_bytes(bif_path, frame_idx, preload_ram=False)
        if not raw or len(raw) < 4 or not raw.startswith(b"\xff\xd8"):
            return False, f"corrupt .bif frame {frame_idx}", index.frame_count
        if use_pillow:
            try:
                from PIL import Image

                with Image.open(io.BytesIO(raw)) as img:
                    img.verify()
            except Exception as exc:
                return (
                    False,
                    f"corrupt .bif frame {frame_idx}: {exc}",
                    index.frame_count,
                )
    return True, "", index.frame_count


def _delete_bif_file(bif_path: str) -> None:
    local = xbmcvfs.translatePath(bif_path) if bif_path.startswith("special://") else bif_path
    if local and "://" not in local and os.path.isfile(local):
        try:
            os.remove(local)
            return
        except OSError:
            pass
    try:
        xbmcvfs.delete(bif_path)
    except (OSError, RuntimeError, ValueError):
        pass


def validate_library(
    root: str,
    *,
    tile_width: int,
    grid: str,
    interval_ms: int,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_format: str = "trickplay",
) -> ValidationReport:
    items: list[SidecarValidation] = []
    for media_path in iter_library_videos(root, should_cancel=should_cancel):
        if should_cancel and should_cancel():
            return ValidationReport(tuple(items), cancelled=True)
        items.append(
            validate_sidecar(
                media_path,
                tile_width=tile_width,
                grid=grid,
                interval_ms=interval_ms,
                debug=debug,
                output_format=output_format,
            )
        )
    return ValidationReport(tuple(items))


def repair_invalid(
    items: tuple[SidecarValidation, ...],
    settings,
    *,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[GenerationResult, ...]:
    from dataclasses import replace
    from bif_format import convert_media_trickplay_to_bif

    repair_settings = replace(settings, overwrite_existing=True)
    results: list[GenerationResult] = []
    for item in items:
        if should_cancel and should_cancel():
            break
        if item.bif_invalid and item.bif_path:
            _delete_bif_file(item.bif_path)
            tiles_ok = (
                not item.missing_tiles
                and not item.corrupt_tiles
                and not item.wrong_dimension_tiles
                and item.present_tiles == item.expected_tiles
                and item.expected_tiles > 0
            )
            if tiles_ok:
                ok, count = convert_media_trickplay_to_bif(
                    item.media_path,
                    preferred_width=settings.tile_width,
                    interval_ms=settings.interval_ms,
                    should_cancel=should_cancel,
                )
                if ok:
                    results.append(
                        GenerationResult(
                            media_path=item.media_path,
                            success=True,
                            elapsed_seconds=0.0,
                            tiles_written=count,
                        )
                    )
                    continue
        results.append(
            generate_trickplay_for_media(
                item.media_path,
                repair_settings,
                should_cancel=should_cancel,
            )
        )
    return tuple(results)
