"""FFmpeg frame-extraction strategies (accurate, fast-seek, fps-batch) and HW fallback state."""

from __future__ import annotations

import os
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import xbmc
import xbmcvfs

from hdr_tone_map import hw_decode_backend_label
from sidecar_storage import (
    _clear_jpg_files,
    _ensure_local_dir,
    _list_jpg_files,
)
from vfs_paths import local_path as _local_path


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay.generator] {message}", level)


def _is_cancelled(should_cancel: Callable[[], bool] | None) -> bool:
    return bool(should_cancel and should_cancel())


def _ffmpeg_cmd_prefix(ffmpeg: str, input_args: tuple[str, ...]) -> list[str]:
    from trickplay_generator import _ffmpeg_cmd_prefix as _gen_prefix

    return _gen_prefix(ffmpeg, input_args)


def _run_subprocess_cancellable(
    cmd: list[str],
    env: dict[str, str],
    timeout: float,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[int | None, str]:
    from trickplay_generator import _run_subprocess_cancellable as _gen_run

    return _gen_run(cmd, env, timeout, should_cancel=should_cancel)


_FAST_FRAME_TIMEOUT_SEC = 25.0
# Accurate still decodes from the start, so later stamps get more time, but a
# hung/corrupt AU must not sit on the 10-minute floor used previously.
_ACCURATE_FRAME_TIMEOUT_CAP_SEC = 180.0
_FAST_BATCH_FPS_MAX_INTERVAL_SEC = 5.0
# Fps-batch wall clock: decode ~frame_count*interval of video. Cap so corrupt
# demux/H.264 hangs fail in ~15 min (weak hardware budget) instead of ~50+.
_FPS_BATCH_TIMEOUT_FLOOR_SEC = 180.0
_FPS_BATCH_TIMEOUT_CAP_SEC = 900.0


@dataclass
class HwExtractState:
    """Per-file hardware extract state; disabled after first HW failure."""

    hw_thumb_vf: str
    hw_input_args: tuple[str, ...]
    sw_thumb_vf: str
    sw_input_args: tuple[str, ...]
    hw_enabled: bool = True
    debug: bool = False
    backend: str = ""
    _logged_disable: bool = field(default=False, repr=False)

    def current(
        self,
    ) -> tuple[str, tuple[str, ...], tuple[str, tuple[str, ...]] | None]:
        if self.hw_enabled:
            return (
                self.hw_thumb_vf,
                self.hw_input_args,
                (self.sw_thumb_vf, self.sw_input_args),
            )
        return self.sw_thumb_vf, self.sw_input_args, None

    def disable_after_failure(self, detail: str, *, context: str) -> None:
        if not self.hw_enabled:
            return
        self.hw_enabled = False
        if self.debug and detail:
            _log(
                f"Hardware decode failed ({context}): {detail[:500]}",
                xbmc.LOGINFO,
            )
        if not self._logged_disable:
            label = hw_decode_backend_label(self.backend) or "HW"
            _log(
                f"Hardware decode ({label}) disabled for this file; "
                "using software decode",
                xbmc.LOGWARNING,
            )
            self._logged_disable = True


# Back-compat alias
WindowsHwExtractState = HwExtractState


@dataclass
class FastExtractState:
    """Per-file Fast extract strategy; sticky after fps-batch fails over to seek."""

    seek_mode_active: bool = False
    _logged_sticky_seek: bool = field(default=False, repr=False)

    def activate_seek_fallback(self) -> None:
        if self.seek_mode_active:
            return
        self.seek_mode_active = True
        if not self._logged_sticky_seek:
            _log(
                "fps batch failed; using per-frame fast seek for remaining tiles",
                xbmc.LOGWARNING,
            )
            self._logged_sticky_seek = True


@dataclass
class AccurateExtractState:
    """Sticky Fast-seek fallback after accurate decode-from-start hits a corrupt AU."""

    fast_fallback_active: bool = False
    _logged_fallback: bool = field(default=False, repr=False)

    def activate_fast_fallback(self, timestamp: float) -> None:
        if self.fast_fallback_active:
            return
        self.fast_fallback_active = True
        if not self._logged_fallback:
            _log(
                f"Accurate extract failed at {timestamp:.1f}s; remaining thumbs "
                "use Fast seek (decode-from-start cannot pass this corrupt region)",
                xbmc.LOGWARNING,
            )
            self._logged_fallback = True


def _accurate_frame_timeout_sec(timestamp: float) -> float:
    """Wall-clock budget for one accurate (decode-then-seek) frame.

    Floor matches Fast seek so a corrupt AU skips in ~25s; cap keeps late
    stamps from waiting 10+ minutes the way the old 600s base did.
    """
    ts = max(float(timestamp), 0.0)
    return max(
        _FAST_FRAME_TIMEOUT_SEC,
        min(
            _ACCURATE_FRAME_TIMEOUT_CAP_SEC,
            _FAST_FRAME_TIMEOUT_SEC + ts * 0.2,
        ),
    )


def _fps_batch_timeout_sec(
    duration_sec: float,
    *,
    cap_sec: float = _FPS_BATCH_TIMEOUT_CAP_SEC,
) -> float:
    """Wall-clock budget for one fps-batch tile decode.

    Scales with the media span being scanned, floored for short tiles and
    capped so hung/corrupt demux cannot block a batch for ~50 minutes.
    """
    span = max(float(duration_sec), 0.0)
    cap = max(float(cap_sec), _FPS_BATCH_TIMEOUT_FLOOR_SEC)
    return min(
        cap,
        max(_FPS_BATCH_TIMEOUT_FLOOR_SEC, span * 0.8 + 60.0),
    )



def _insert_before_output(cmd: list[str], extra: tuple[str, ...]) -> list[str]:
    if not extra:
        return cmd
    return [*cmd[:-1], *extra, cmd[-1]]


def _sw_extract_fallback(
    sw_fallback: tuple[str, tuple[str, ...]] | None,
) -> tuple[str, tuple[str, ...]] | None:
    if not sw_fallback:
        return None
    thumb_vf, input_args = sw_fallback
    if not thumb_vf:
        return None
    return thumb_vf, input_args


def _active_extract_args(
    thumb_vf: str,
    ffmpeg_input_args: tuple[str, ...],
    hw_state: HwExtractState | None,
) -> tuple[str, tuple[str, ...]]:
    if hw_state is not None:
        vf, args, _ = hw_state.current()
        return vf, args
    return thumb_vf, ffmpeg_input_args


def _sw_retry_after_hw_failure(
    hw_state: HwExtractState | None,
    sw_fallback: tuple[str, tuple[str, ...]] | None,
    detail: str,
    *,
    context: str,
    retry_log: str,
) -> tuple[str, tuple[str, ...]] | None:
    if hw_state is not None and hw_state.hw_enabled:
        hw_state.disable_after_failure(detail, context=context)
        _log(retry_log, xbmc.LOGINFO)
        return hw_state.sw_thumb_vf, hw_state.sw_input_args
    fallback = _sw_extract_fallback(sw_fallback)
    if fallback:
        _log(retry_log, xbmc.LOGINFO)
    return fallback


def _should_use_fps_batch(
    interval_sec: float,
    *,
    apply_tonemap: bool,
    hw_state: HwExtractState | None,
    force_fast_seek: bool = False,
) -> bool:
    if force_fast_seek:
        return False
    # Dense stamps: one continuous decode is faster. Default 10s interval is
    # a wide seek; fps-batch on a corrupt AU blocked a tile for ~15 minutes.
    _ = (apply_tonemap, hw_state)
    return interval_sec <= _FAST_BATCH_FPS_MAX_INTERVAL_SEC


def _active_batch_extract(
    batch_vf: str,
    ffmpeg_input_args: tuple[str, ...],
    hw_state: HwExtractState | None,
) -> tuple[str, tuple[str, ...]]:
    if hw_state is None:
        return batch_vf, ffmpeg_input_args
    active_thumb, active_args, _ = hw_state.current()
    comma = batch_vf.find(",")
    if batch_vf.startswith("fps=") and comma >= 0:
        return f"{batch_vf[: comma + 1]}{active_thumb}", active_args
    return active_thumb, active_args


def _ffmpeg_cmd_prefix(ffmpeg: str, ffmpeg_input_args: tuple[str, ...] = ()) -> list[str]:
    return [ffmpeg, "-y", "-loglevel", "error", *ffmpeg_input_args]


def _extract_frame_accurate(
    ffmpeg: str,
    env: dict[str, str],
    ffmpeg_input: str,
    timestamp: float,
    tile_width: int,
    output_path: str,
    thumb_vf: str,
    thumb_index: int = 0,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_color_args: tuple[str, ...] = (),
    ffmpeg_input_args: tuple[str, ...] = (),
    sw_fallback: tuple[str, tuple[str, ...]] | None = None,
    hw_state: HwExtractState | None = None,
) -> bool:
    """Extract one thumbnail with seek after input (frame-accurate, slower)."""
    if _is_cancelled(should_cancel):
        return False

    thumb_vf, ffmpeg_input_args = _active_extract_args(
        thumb_vf, ffmpeg_input_args, hw_state
    )

    local_out = _local_path(output_path)
    _ensure_local_dir(os.path.dirname(local_out))
    timeout = _accurate_frame_timeout_sec(timestamp)
    cmd = [
        *_ffmpeg_cmd_prefix(ffmpeg, ffmpeg_input_args),
        "-i",
        ffmpeg_input,
        "-ss",
        f"{max(timestamp, 0.0):.3f}",
        "-an",
        "-sn",
        "-dn",
        "-frames:v",
        "1",
        "-vf",
        thumb_vf,
        "-q:v",
        "2",
        local_out,
    ]
    cmd = _insert_before_output(cmd, output_color_args)
    returncode, detail = _run_subprocess_cancellable(cmd, env, timeout, should_cancel)
    if returncode is None:
        return False
    if returncode != 0:
        sw = _sw_retry_after_hw_failure(
            hw_state,
            sw_fallback,
            detail,
            context=f"accurate seek {timestamp:.1f}s",
            retry_log=(
                f"Frame extract failed at {timestamp:.1f}s with hardware decode; "
                "retrying with software decode"
            ),
        )
        if sw:
            return _extract_frame_accurate(
                ffmpeg,
                env,
                ffmpeg_input,
                timestamp,
                tile_width,
                output_path,
                sw[0],
                thumb_index=thumb_index,
                debug=debug,
                should_cancel=should_cancel,
                output_color_args=output_color_args,
                ffmpeg_input_args=sw[1],
                hw_state=hw_state,
            )
        _log(f"Frame extract failed at {timestamp:.1f}s: {detail}", xbmc.LOGWARNING)
        return False

    if debug:
        _log(f"Extracted frame at {timestamp:.1f}s -> {output_path}")
    return os.path.isfile(local_out) or xbmcvfs.exists(output_path)


def _extract_frame_fast(
    ffmpeg: str,
    env: dict[str, str],
    ffmpeg_input: str,
    timestamp: float,
    tile_width: int,
    output_path: str,
    thumb_vf: str,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_color_args: tuple[str, ...] = (),
    ffmpeg_input_args: tuple[str, ...] = (),
    sw_fallback: tuple[str, tuple[str, ...]] | None = None,
    hw_state: HwExtractState | None = None,
) -> bool:
    """Extract one thumbnail with fast seek before input (keyframe-aligned)."""
    if _is_cancelled(should_cancel):
        return False

    thumb_vf, ffmpeg_input_args = _active_extract_args(
        thumb_vf, ffmpeg_input_args, hw_state
    )

    local_out = _local_path(output_path)
    _ensure_local_dir(os.path.dirname(local_out))
    cmd = [
        *_ffmpeg_cmd_prefix(ffmpeg, ffmpeg_input_args),
        "-ss",
        f"{max(timestamp, 0.0):.3f}",
        "-i",
        ffmpeg_input,
        "-an",
        "-sn",
        "-dn",
        "-frames:v",
        "1",
        "-vf",
        thumb_vf,
        "-q:v",
        "2",
        local_out,
    ]
    cmd = _insert_before_output(cmd, output_color_args)
    returncode, detail = _run_subprocess_cancellable(
        cmd, env, _FAST_FRAME_TIMEOUT_SEC, should_cancel
    )
    if returncode is None:
        return False
    if returncode != 0:
        sw = _sw_retry_after_hw_failure(
            hw_state,
            sw_fallback,
            detail,
            context=f"fast seek {timestamp:.1f}s",
            retry_log=(
                f"Fast frame extract failed at {timestamp:.1f}s with hardware decode; "
                "retrying with software decode"
            ),
        )
        if sw:
            return _extract_frame_fast(
                ffmpeg,
                env,
                ffmpeg_input,
                timestamp,
                tile_width,
                output_path,
                sw[0],
                debug=debug,
                should_cancel=should_cancel,
                output_color_args=output_color_args,
                ffmpeg_input_args=sw[1],
                hw_state=hw_state,
            )
        _log(f"Fast frame extract failed at {timestamp:.1f}s: {detail}", xbmc.LOGWARNING)
        return False

    if not (os.path.isfile(local_out) or xbmcvfs.exists(output_path)):
        _log(
            f"Fast frame extract produced no output at {timestamp:.1f}s "
            f"(path={local_out!r})",
            xbmc.LOGWARNING,
        )
        return False

    if debug:
        _log(f"Fast extracted frame at {timestamp:.1f}s -> {output_path}")
    return os.path.isfile(local_out) or xbmcvfs.exists(output_path)


def _extract_tile_batch_fps(
    ffmpeg: str,
    env: dict[str, str],
    ffmpeg_input: str,
    tile_start: float,
    frame_count: int,
    interval_sec: float,
    tile_width: int,
    output_dir: str,
    batch_vf: str,
    tile_index: int = 0,
    tile_count: int = 1,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_color_args: tuple[str, ...] = (),
    ffmpeg_input_args: tuple[str, ...] = (),
    sw_fallback: tuple[str, tuple[str, ...]] | None = None,
    hw_state: HwExtractState | None = None,
    timeout_cap_sec: float = _FPS_BATCH_TIMEOUT_CAP_SEC,
) -> list[str]:
    if _is_cancelled(should_cancel) or frame_count <= 0:
        return []

    active_batch_vf, ffmpeg_input_args = _active_batch_extract(
        batch_vf, ffmpeg_input_args, hw_state
    )
    sw_fallback_for_batch = sw_fallback
    if hw_state is not None and hw_state.hw_enabled:
        sw_fallback_for_batch = (hw_state.sw_thumb_vf, hw_state.sw_input_args)

    _ensure_local_dir(output_dir)
    local_dir = _local_path(output_dir)
    duration = max(frame_count * interval_sec, interval_sec)
    timeout = _fps_batch_timeout_sec(duration, cap_sec=timeout_cap_sec)
    pattern = os.path.join(local_dir, "%05d.jpg")

    _log(
        f"Tile {tile_index + 1}/{tile_count}: fps batch "
        f"{frame_count} frame(s) from {tile_start:.1f}s "
        f"(~{duration:.0f}s decode, timeout {timeout:.0f}s)"
    )

    cmd = [
        *_ffmpeg_cmd_prefix(ffmpeg, ffmpeg_input_args),
        # Soften corrupt EBML/H.264 packets so continuous decode can survive
        # remux glitches; still fails closed if zero frames are produced.
        "-fflags",
        "+discardcorrupt",
        "-ss",
        f"{max(tile_start, 0.0):.3f}",
        "-i",
        ffmpeg_input,
        "-t",
        f"{duration:.3f}",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        active_batch_vf,
        "-frames:v",
        str(frame_count),
        "-q:v",
        "2",
        pattern,
    ]
    cmd = _insert_before_output(cmd, output_color_args)
    returncode, detail = _run_subprocess_cancellable(cmd, env, timeout, should_cancel)
    if returncode is None:
        return []
    if returncode != 0:
        sw = _sw_retry_after_hw_failure(
            hw_state,
            sw_fallback_for_batch,
            detail,
            context=f"fps batch {tile_start:.1f}s",
            retry_log=(
                f"Tile fps batch failed at {tile_start:.1f}s with hardware decode; "
                "retrying with software decode"
            ),
        )
        if sw:
            comma = batch_vf.find(",")
            if batch_vf.startswith("fps=") and comma >= 0:
                sw_batch_vf = f"{batch_vf[: comma + 1]}{sw[0]}"
            else:
                sw_batch_vf = sw[0]
            return _extract_tile_batch_fps(
                ffmpeg,
                env,
                ffmpeg_input,
                tile_start,
                frame_count,
                interval_sec,
                tile_width,
                output_dir,
                sw_batch_vf,
                tile_index=tile_index,
                tile_count=tile_count,
                debug=debug,
                should_cancel=should_cancel,
                output_color_args=output_color_args,
                ffmpeg_input_args=sw[1],
                hw_state=hw_state,
            )
        reason = (detail or "").strip() or "unknown error"
        if reason == "timeout" or "timeout" in reason.lower():
            _log(
                f"Tile fps batch timed out after {timeout:.0f}s at {tile_start:.1f}s "
                f"({frame_count} frame(s))",
                xbmc.LOGWARNING,
            )
        else:
            _log(
                f"Tile fps batch failed at {tile_start:.1f}s "
                f"({frame_count} frame(s)): {reason[:500]}",
                xbmc.LOGWARNING,
            )
        return []

    frame_paths = _list_jpg_files(output_dir)[:frame_count]
    if not frame_paths:
        _log(
            f"Tile fps batch produced no JPEGs at {tile_start:.1f}s "
            f"(dir={local_dir!r})",
            xbmc.LOGWARNING,
        )
        return []

    _log(
        f"Tile {tile_index + 1}/{tile_count}: fps batch extracted "
        f"{len(frame_paths)} frame(s)"
    )
    if debug:
        _log(f"Batch frames -> {output_dir}")
    return frame_paths


def _copy_fast_frame(src: str, dest: str) -> bool:
    """Copy a local JPEG so a missed timestamp still occupies its grid cell."""
    local_src = _local_path(src)
    local_dest = _local_path(dest)
    if not local_src or not os.path.isfile(local_src):
        return False
    if local_src == local_dest:
        return True
    try:
        _ensure_local_dir(os.path.dirname(local_dest))
        shutil.copy2(local_src, local_dest)
    except OSError:
        return False
    return os.path.isfile(local_dest)


def _extract_tile_with_reuse(
    start_index: int,
    frame_count: int,
    interval_sec: float,
    output_dir: str,
    tile_index: int,
    tile_count: int,
    should_cancel: Callable[[], bool] | None,
    mode_label: str,
    extract_one: Callable[[int, float, str], bool],
) -> list[str]:
    """Per-frame extract; copy the previous JPEG when a timestamp fails."""
    if _is_cancelled(should_cancel) or frame_count <= 0:
        return []

    _ensure_local_dir(output_dir)
    tile_start = start_index * interval_sec
    started_at = time.monotonic()
    _log(
        f"Tile {tile_index + 1}/{tile_count}: {mode_label} "
        f"{frame_count} frame(s) every {interval_sec:.1f}s from {tile_start:.1f}s"
    )

    frame_paths: list[str] = []
    pending_holes: list[str] = []
    skipped = 0
    for offset in range(frame_count):
        if _is_cancelled(should_cancel):
            return []
        thumb_index = start_index + offset
        timestamp = thumb_index * interval_sec
        frame_path = os.path.join(output_dir, f"{offset:05d}.jpg")
        extracted = extract_one(thumb_index, timestamp, frame_path)
        if not extracted:
            reused = False
            if frame_paths and _copy_fast_frame(frame_paths[-1], frame_path):
                reused = True
                skipped += 1
                frame_paths.append(frame_path)
            else:
                pending_holes.append(frame_path)
            if reused:
                _log(
                    f"Tile {tile_index + 1}/{tile_count}: thumb "
                    f"{offset + 1}/{frame_count} at {timestamp:.1f}s failed; "
                    "reused previous frame and continuing",
                    xbmc.LOGWARNING,
                )
            else:
                _log(
                    f"Tile {tile_index + 1}/{tile_count}: {mode_label} failed at "
                    f"{timestamp:.1f}s (no frames yet); trying later timestamps",
                    xbmc.LOGWARNING,
                )
            continue
        if pending_holes:
            for hole in pending_holes:
                if _copy_fast_frame(frame_path, hole):
                    frame_paths.append(hole)
                    skipped += 1
            pending_holes.clear()
        frame_paths.append(frame_path)
        elapsed = time.monotonic() - started_at
        completed = offset + 1
        remaining = frame_count - completed
        eta = (elapsed / completed) * remaining if completed else 0.0
        _log(
            f"Tile {tile_index + 1}/{tile_count}: thumb {offset + 1}/{frame_count} "
            f"at {timestamp:.1f}s ({elapsed:.1f}s elapsed, "
            f"~{eta:.0f}s remaining)"
        )

    if pending_holes and not frame_paths:
        _log(
            f"Tile {tile_index + 1}/{tile_count}: {mode_label} failed "
            f"(no frames extracted)",
            xbmc.LOGWARNING,
        )
        return []

    _log(
        f"Tile {tile_index + 1}/{tile_count}: {mode_label} extracted "
        f"{len(frame_paths)} frame(s)"
        + (f" ({skipped} reused after failed seek)" if skipped else "")
    )
    return frame_paths


def _extract_tile_fast_seek(
    ffmpeg: str,
    env: dict[str, str],
    ffmpeg_input: str,
    start_index: int,
    frame_count: int,
    interval_sec: float,
    tile_width: int,
    output_dir: str,
    thumb_vf: str,
    tile_index: int = 0,
    tile_count: int = 1,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_color_args: tuple[str, ...] = (),
    ffmpeg_input_args: tuple[str, ...] = (),
    sw_fallback: tuple[str, tuple[str, ...]] | None = None,
    hw_state: HwExtractState | None = None,
) -> list[str]:
    """Extract one frame per interval via fast seek (-ss before -i)."""

    def _one(_thumb_index: int, timestamp: float, frame_path: str) -> bool:
        gen_mod = sys.modules.get("trickplay_generator")
        extract_fast = getattr(gen_mod, "_extract_frame_fast", _extract_frame_fast)
        return extract_fast(
            ffmpeg,
            env,
            ffmpeg_input,
            timestamp,
            tile_width,
            frame_path,
            thumb_vf,
            debug=debug,
            should_cancel=should_cancel,
            output_color_args=output_color_args,
            ffmpeg_input_args=ffmpeg_input_args,
            sw_fallback=sw_fallback,
            hw_state=hw_state,
        )

    return _extract_tile_with_reuse(
        start_index,
        frame_count,
        interval_sec,
        output_dir,
        tile_index,
        tile_count,
        should_cancel,
        "fast seek",
        _one,
    )


def _extract_tile_accurate(
    ffmpeg: str,
    env: dict[str, str],
    ffmpeg_input: str,
    start_index: int,
    frame_count: int,
    interval_sec: float,
    tile_width: int,
    output_dir: str,
    thumb_vf: str,
    tile_index: int = 0,
    tile_count: int = 1,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    output_color_args: tuple[str, ...] = (),
    ffmpeg_input_args: tuple[str, ...] = (),
    sw_fallback: tuple[str, tuple[str, ...]] | None = None,
    hw_state: HwExtractState | None = None,
    accurate_state: AccurateExtractState | None = None,
) -> list[str]:
    """Extract one frame per interval via accurate seek (-ss after -i)."""
    if accurate_state is None:
        accurate_state = AccurateExtractState()

    def _one(thumb_index: int, timestamp: float, frame_path: str) -> bool:
        gen_mod = sys.modules.get("trickplay_generator")
        extract_acc = getattr(gen_mod, "_extract_frame_accurate", _extract_frame_accurate)
        extract_fast = getattr(gen_mod, "_extract_frame_fast", _extract_frame_fast)
        if not accurate_state.fast_fallback_active:
            if extract_acc(
                ffmpeg,
                env,
                ffmpeg_input,
                timestamp,
                tile_width,
                frame_path,
                thumb_vf,
                thumb_index=thumb_index,
                debug=debug,
                should_cancel=should_cancel,
                output_color_args=output_color_args,
                ffmpeg_input_args=ffmpeg_input_args,
                sw_fallback=sw_fallback,
                hw_state=hw_state,
            ):
                return True
            accurate_state.activate_fast_fallback(timestamp)
        return extract_fast(
            ffmpeg,
            env,
            ffmpeg_input,
            timestamp,
            tile_width,
            frame_path,
            thumb_vf,
            debug=debug,
            should_cancel=should_cancel,
            output_color_args=output_color_args,
            ffmpeg_input_args=ffmpeg_input_args,
            sw_fallback=sw_fallback,
            hw_state=hw_state,
        )

    return _extract_tile_with_reuse(
        start_index,
        frame_count,
        interval_sec,
        output_dir,
        tile_index,
        tile_count,
        should_cancel,
        "accurate",
        _one,
    )


