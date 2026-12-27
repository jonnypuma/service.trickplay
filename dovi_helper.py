"""Dolby Vision (dovi_tool) discovery, profile probing, and MKV->HEVC conversion."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable

import xbmc
import xbmcvfs

from ffmpeg_media import resolve_ffmpeg_media_path
from ffmpeg_tools import (
    _local_path,
    close_process_pipes,
    default_dovi_tool_path,
    legacy_dovi_tool_paths,
    migrate_legacy_dovi_tool_if_needed,
    subprocess_hide_window_kwargs,
)
from temp_cleanup import DOVI_TEMP_ROOT

_DOVI_PROFILE_RE = re.compile(r"profile[^0-9]*([0-9]{1,2})", re.IGNORECASE)
_DOVI_RPU_EXTRACT_SEC = 2.0
_DOVI_PROBE_TIMEOUT_SEC = 90.0
_DOVI_CONVERT_TIMEOUT_MIN_SEC = 600.0
_DOVI_CONVERT_TIMEOUT_MAX_SEC = 7200.0


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay.generator] {message}", level)


def _dovi_prep_temp_root() -> str:
    """Large-temp root on special://temp (not OS /tmp — often too small on CoreELEC)."""
    os.makedirs(DOVI_TEMP_ROOT, exist_ok=True)
    return DOVI_TEMP_ROOT


def _create_dovi_prep_work_dir() -> str:
    work = os.path.join(_dovi_prep_temp_root(), uuid.uuid4().hex)
    os.makedirs(work, exist_ok=True)
    return work


def _media_file_size_bytes(local_path: str) -> int:
    try:
        if os.path.isfile(local_path):
            return os.path.getsize(local_path)
    except OSError:
        pass
    try:
        stat_obj = xbmcvfs.Stat(local_path)
        size = getattr(stat_obj, "st_size", None)
        if callable(size):
            size = size()
        if size is None:
            size = getattr(stat_obj, "size", None)
            if callable(size):
                size = size()
        return int(size or 0)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 0


def _disk_free_bytes(path: str) -> int | None:
    try:
        local = xbmcvfs.translatePath(path) if path.startswith("special://") else path
        return shutil.disk_usage(local).free
    except OSError:
        return None


def _dovi_convert_disk_check(local_input: str, work_dir: str) -> bool:
    """Ensure enough free space for a full-file HEVC rewrite (~source video size)."""
    source_size = _media_file_size_bytes(local_input)
    if source_size <= 0:
        return True
    needed = int(source_size * 1.1) + (32 * 1024 * 1024)
    free = _disk_free_bytes(work_dir)
    if free is None:
        return True
    if free >= needed:
        _log(
            f"Dolby Vision prep: {free // (1024 * 1024)} MB free at {work_dir} "
            f"(need ~{needed // (1024 * 1024)} MB for converted HEVC)"
        )
        return True
    _log(
        f"Dolby Vision prep: not enough disk space at {work_dir}: "
        f"need ~{needed // (1024 * 1024)} MB, have {free // (1024 * 1024)} MB. "
        f"Profile 5 convert writes a full HEVC copy under special://temp — "
        f"free space on /storage or run batch generation on a device with more temp storage",
        xbmc.LOGERROR,
    )
    return False


def _dovi_tool_candidates() -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def add(path: str) -> None:
        key = path if path in ("dovi_tool", "dovi_tool.exe") else (_local_path(path) or path)
        if key not in seen:
            seen.add(key)
            candidates.append(path)

    add(default_dovi_tool_path())
    for legacy in legacy_dovi_tool_paths():
        add(legacy)
    for name in ("dovi_tool", "dovi_tool.exe"):
        add(name)
    return candidates


def find_dovi_tool() -> str | None:
    """Return path to a runnable dovi_tool in generator bin/, legacy add-on root, or PATH."""
    return _find_dovi_tool()


def _dovi_tool_runs(path: str) -> bool:
    local = path
    try:
        import xbmcvfs

        local = xbmcvfs.translatePath(path) if path.startswith("special://") else path
    except (RuntimeError, ImportError):
        pass
    if not local or not os.path.isfile(local):
        return False
    try:
        result = subprocess.run(
            [local, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **subprocess_hide_window_kwargs(),
        )
        return result.returncode == 0
    except OSError as exc:
        if getattr(exc, "errno", None) == 8:
            _log(
                f"dovi_tool at {path!r} is not runnable on this CPU (wrong architecture?)",
                xbmc.LOGWARNING,
            )
        return False


def _try_remove_broken_dovi_tool(path: str) -> None:
    """Remove a non-runnable dovi_tool binary left in the add-on folder (wrong arch)."""
    if path in ("dovi_tool", "dovi_tool.exe"):
        return
    local = path
    try:
        local = xbmcvfs.translatePath(path) if path.startswith("special://") else path
    except (RuntimeError, ValueError):
        pass
    if not local or not os.path.isfile(local):
        return
    try:
        result = subprocess.run(
            [local, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **subprocess_hide_window_kwargs(),
        )
        if result.returncode == 0:
            return
    except OSError:
        pass
    _log(
        f"Removing unusable dovi_tool at {local} (wrong architecture or corrupt)",
        xbmc.LOGWARNING,
    )
    try:
        os.remove(local)
    except OSError:
        pass


def _find_dovi_tool() -> str | None:
    migrate_legacy_dovi_tool_if_needed()
    for candidate in _dovi_tool_candidates():
        if candidate in ("dovi_tool", "dovi_tool.exe"):
            found = shutil.which(candidate)
            if found and _dovi_tool_runs(found):
                return found
            continue
        if xbmcvfs.exists(candidate) or os.path.isfile(candidate):
            if _dovi_tool_runs(candidate):
                return candidate
            _try_remove_broken_dovi_tool(candidate)
    return None


def _parse_dovi_profile_from_ffprobe_json(payload: str) -> str | None:
    from hdr_tone_map import _dovi_profile_from_side_entry

    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    for stream in data.get("streams") or []:
        if (stream.get("codec_type") or "").lower() != "video":
            continue
        if _video_stream_is_enhancement_layer(stream):
            return "7"
        for side in stream.get("side_data_list") or []:
            profile = _dovi_profile_from_side_entry(side)
            if profile:
                return profile
    for frame in data.get("frames") or []:
        for side in frame.get("side_data_list") or []:
            profile = _dovi_profile_from_side_entry(side)
            if profile:
                return profile
    return None


def probe_dovi_profile(
    media_path: str,
    ffprobe: str,
    env: dict[str, str] | None,
    *,
    ffmpeg: str | None = None,
    debug: bool = False,
) -> str | None:
    """Return Dolby Vision profile string from ffprobe or dovi_tool, or None."""
    if not media_path or not ffprobe:
        return None
    ffmpeg_input, use_vfs_stream = resolve_ffmpeg_media_path(media_path)
    if use_vfs_stream:
        return None
    local_path = ffmpeg_input
    if not local_path or not (
        os.path.isfile(local_path) or xbmcvfs.exists(local_path)
    ):
        return None

    from hdr_tone_map import _ffprobe_json

    stream_args = [
        "-v",
        "error",
        "-show_entries",
        _stream_probe_entries(),
        "-of",
        "json",
        local_path,
    ]
    payload = _ffprobe_json(ffprobe, stream_args, env, 120.0)
    if payload:
        profile = _parse_dovi_profile_from_ffprobe_json(payload)
        if profile:
            if debug:
                _log(f"Dolby Vision profile from stream side_data: {profile}")
            return profile

    frame_args = [
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-read_intervals",
        "%+#1",
        "-show_frames",
        "-show_entries",
        "frame=side_data_list",
        "-of",
        "json",
        local_path,
    ]
    payload = _ffprobe_json(ffprobe, frame_args, env, 180.0)
    if payload:
        profile = _parse_dovi_profile_from_ffprobe_json(payload)
        if profile:
            if debug:
                _log(f"Dolby Vision profile from first frame side_data: {profile}")
            return profile

    if ffmpeg:
        profile = _dovi_profile_from_dovi_tool(
            local_path, ffmpeg, env, debug=debug
        )
        if profile and debug:
            _log(f"Dolby Vision profile from dovi_tool RPU: {profile}")
        return profile
    return None


def _ffmpeg_demux_hevc_pipe_cmd(
    ffmpeg: str,
    local_input: str,
    *,
    max_sec: float | None = None,
) -> list[str]:
    """Demux the primary video track to annex-B HEVC on stdout (for dovi_tool)."""
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        local_input,
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb",
    ]
    if max_sec is not None:
        cmd.extend(["-t", f"{max_sec:.3f}"])
    cmd.extend(["-f", "hevc", "-"])
    return cmd


def _dovi_profile_from_dovi_tool(
    local_path: str,
    ffmpeg: str,
    env: dict[str, str] | None,
    *,
    debug: bool = False,
) -> str | None:
    """Read DOVI profile from the first RPU via dovi_tool info."""
    dovi_tool = _find_dovi_tool()
    if not dovi_tool:
        return None

    rpu_fd, rpu_file = tempfile.mkstemp(suffix=".bin", prefix="trickplay_dovi_rpu_")
    os.close(rpu_fd)
    try:
        extract_cmd = [dovi_tool, "extract-rpu", "-", "-o", rpu_file]
        ff_proc = None
        dt_proc = None
        try:
            ff_proc = subprocess.Popen(
                _ffmpeg_demux_hevc_pipe_cmd(
                    ffmpeg, local_path, max_sec=_DOVI_RPU_EXTRACT_SEC
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env, **subprocess_hide_window_kwargs(),
            )
            dt_proc = subprocess.Popen(
                extract_cmd,
                stdin=ff_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env, **subprocess_hide_window_kwargs(),
            )
            if ff_proc.stdout is not None:
                ff_proc.stdout.close()
            dt_proc.communicate(timeout=_DOVI_PROBE_TIMEOUT_SEC)
            ff_proc.wait(timeout=5)
        finally:
            close_process_pipes(dt_proc, ff_proc)

        if not os.path.isfile(rpu_file) or os.path.getsize(rpu_file) <= 0:
            if debug:
                _log(
                    f"dovi_tool profile probe: no RPU for "
                    f"{os.path.basename(local_path)}"
                )
            return None

        completed = subprocess.run(
            [dovi_tool, "info", "-i", rpu_file, "-f", "0"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30.0,
            env=env, **subprocess_hide_window_kwargs(),
        )
        profile = _dovi_profile_from_info_output(
            completed.stdout or completed.stderr or ""
        )
        if profile and profile != "unknown":
            return profile
        return None
    except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired) as exc:
        if debug:
            _log(f"dovi_tool profile probe failed: {exc}", xbmc.LOGWARNING)
        return None
    finally:
        try:
            os.remove(rpu_file)
        except OSError:
            pass


def _run_dovi_convert_mkv_to_hevc(
    ffmpeg: str,
    dovi_tool: str,
    local_input: str,
    convert_cmd: list[str],
    hevc_out: str,
    env: dict[str, str] | None,
    *,
    timeout: float,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """
    Demux MKV/MP4 to annex-B HEVC, pipe through dovi_tool convert to a .hevc file.

    dovi_tool convert does not accept Matroska; ffmpeg must demux first.
    """
    dovi_cmd = [*convert_cmd, "-", "-o", hevc_out]
    ff_proc: subprocess.Popen[bytes] | None = None
    dt_proc: subprocess.Popen[bytes] | None = None
    try:
        ff_proc = subprocess.Popen(
            _ffmpeg_demux_hevc_pipe_cmd(ffmpeg, local_input),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env, **subprocess_hide_window_kwargs(),
        )
        dt_proc = subprocess.Popen(
            dovi_cmd,
            stdin=ff_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env, **subprocess_hide_window_kwargs(),
        )
        if ff_proc.stdout is not None:
            ff_proc.stdout.close()
        _stdout, dt_stderr = dt_proc.communicate(timeout=timeout)
        ff_returncode = ff_proc.wait(timeout=30)
        if should_cancel and should_cancel():
            return False, "cancelled"
        if dt_proc.returncode != 0:
            detail = (dt_stderr or b"").decode("utf-8", errors="replace").strip()
            if ff_returncode != 0:
                detail = f"{detail} (ffmpeg rc={ff_returncode})".strip()
            return False, detail or f"dovi_tool convert rc={dt_proc.returncode}"
        if not os.path.isfile(hevc_out) or os.path.getsize(hevc_out) <= 0:
            return False, "dovi_tool convert produced no output"
        return True, ""
    except subprocess.TimeoutExpired:
        for proc in (dt_proc, ff_proc):
            if proc is not None:
                proc.kill()
                proc.communicate()
        return False, f"timed out after {int(timeout)}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    finally:
        close_process_pipes(dt_proc, ff_proc)


def dovi_profile_needs_convert(profile: str | None) -> bool:
    """
    True when dovi_tool must rewrite the bitstream before zscale tonemap.

    Profile 5 (IPT-PQ / web-DV) has no HDR10 base layer — zscale alone tinting.
    Profiles 7 and 8 carry an HDR10-compatible base layer; zscale+tonemap is enough.
    """
    if not profile:
        return False
    normalized = str(profile).strip().lower().split(".")[0]
    if not normalized.isdigit():
        return False
    return int(normalized) == 5


def is_dv_profile_5(
    media_path: str,
    ffprobe: str,
    env: dict[str, str] | None,
    *,
    ffmpeg: str | None = None,
    debug: bool = False,
) -> bool:
    """True when media is Dolby Vision profile 5 (needs dovi_tool convert for tonemap)."""
    if not media_path or not ffprobe:
        return False
    from hdr_tone_map import probe_video_is_dolby_vision

    if not probe_video_is_dolby_vision(
        media_path,
        ffprobe,
        env,
        ffmpeg=ffmpeg,
        debug=debug,
    ):
        return False
    profile = probe_dovi_profile(
        media_path,
        ffprobe,
        env,
        ffmpeg=ffmpeg,
        debug=debug,
    )
    return dovi_profile_needs_convert(profile)


def _dovi_convert_command(
    dovi_tool: str,
    profile: str | None,
    *,
    has_enhancement_layer: bool = False,
) -> list[str]:
    """dovi_tool argv ending before input path (includes 'convert'). Profile 5 only."""
    if not dovi_profile_needs_convert(profile):
        return []
    return [dovi_tool, "-m", "3", "convert"]


def _media_has_dovi_enhancement_layer(
    media_path: str,
    ffprobe: str,
    env: dict[str, str] | None,
) -> bool:
    if not media_path or not ffprobe:
        return False
    ffmpeg_input, use_vfs_stream = resolve_ffmpeg_media_path(media_path)
    if use_vfs_stream:
        return False
    local_path = ffmpeg_input
    if not local_path or not (
        os.path.isfile(local_path) or xbmcvfs.exists(local_path)
    ):
        return False
    stream_args = [
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name:stream_tags=title",
        "-of",
        "json",
        local_path,
    ]
    payload = _ffprobe_json(ffprobe, stream_args, env, 120.0)
    if not payload:
        return False
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return False
    for stream in data.get("streams") or []:
        if _video_stream_is_enhancement_layer(stream):
            return True
    return False


def prepare_dovi_zscale_media(
    media_path: str,
    ffmpeg: str,
    ffprobe: str,
    env: dict[str, str] | None,
    *,
    duration_sec: float = 0.0,
    debug: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[str | None, str | None]:
    """
    Convert Profile 5 DV to 8.1-compatible HEVC for zscale tonemap.

    Returns (prepared_hevc_path, temp_dir). temp_dir must be removed by caller.
    """
    dovi_tool = _find_dovi_tool()
    if not dovi_tool:
        _log(
            "Dolby Vision on this device requires dovi_tool (no Vulkan for libplacebo); "
            "install dovi_tool via batch Run or place it in generator ffmpeg bin/ "
            "(see README)",
            xbmc.LOGERROR,
        )
        return None, None

    ffmpeg_input, use_vfs_stream = resolve_ffmpeg_media_path(media_path)
    if use_vfs_stream:
        _log(
            "Dolby Vision dovi_tool convert cannot run on VFS stream paths",
            xbmc.LOGERROR,
        )
        return None, None
    local_input = ffmpeg_input
    if not local_input or not (
        os.path.isfile(local_input) or xbmcvfs.exists(local_input)
    ):
        _log(f"Dolby Vision prep: media not found: {media_path!r}", xbmc.LOGERROR)
        return None, None

    profile = probe_dovi_profile(
        media_path, ffprobe, env, ffmpeg=ffmpeg, debug=debug
    )
    has_el = _media_has_dovi_enhancement_layer(media_path, ffprobe, env)
    convert_cmd = _dovi_convert_command(
        dovi_tool, profile, has_enhancement_layer=has_el
    )
    if not convert_cmd:
        _log(
            f"Dolby Vision profile {profile or 'unknown'}: "
            "zscale+tonemap on source (no dovi_tool convert needed)"
        )
        return local_input, None

    work_dir = _create_dovi_prep_work_dir()
    if not _dovi_convert_disk_check(local_input, work_dir):
        shutil.rmtree(work_dir, ignore_errors=True)
        return None, None

    hevc_out = os.path.join(work_dir, "converted.hevc")
    mode_label = " ".join(convert_cmd[1:-1]) if len(convert_cmd) > 2 else "convert"
    _log(
        f"Dolby Vision profile {profile}: converting {os.path.basename(media_path)} "
        f"via ffmpeg pipe → dovi_tool ({mode_label}) + zscale "
        f"(temp {work_dir}) — one-time step, may take several minutes"
    )

    timeout = min(
        max(
            _DOVI_CONVERT_TIMEOUT_MIN_SEC,
            duration_sec * 1.5 + 120.0,
        ),
        _DOVI_CONVERT_TIMEOUT_MAX_SEC,
    )
    try:
        ok, detail = _run_dovi_convert_mkv_to_hevc(
            ffmpeg,
            dovi_tool,
            local_input,
            convert_cmd,
            hevc_out,
            env,
            timeout=timeout,
            should_cancel=should_cancel,
        )
        if should_cancel and should_cancel():
            shutil.rmtree(work_dir, ignore_errors=True)
            return None, None
        if not ok:
            _log(f"dovi_tool convert failed: {detail[:500]}", xbmc.LOGERROR)
            shutil.rmtree(work_dir, ignore_errors=True)
            return None, None

        _log(
            f"Dolby Vision prep complete -> {hevc_out} "
            f"({os.path.getsize(hevc_out) // (1024 * 1024)} MB)"
        )
        return hevc_out, work_dir
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"Dolby Vision prep failed: {exc}", xbmc.LOGERROR)
        shutil.rmtree(work_dir, ignore_errors=True)
        return None, None


def _dovi_profile_from_info_output(payload: str) -> str | None:
    stripped = (payload or "").strip()
    if not stripped:
        return None
    try:
        info = json.loads(stripped)
    except json.JSONDecodeError:
        match = _DOVI_PROFILE_RE.search(stripped)
        return match.group(1) if match else "unknown"
    for key in ("dovi_profile", "dv_profile", "profile"):
        value = info.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return "unknown"


def _probe_hdr_via_dovi_tool(
    local_path: str,
    ffmpeg: str,
    env: dict[str, str] | None,
    *,
    debug: bool = False,
) -> tuple[bool, str]:
    dovi_tool = _find_dovi_tool()
    if not dovi_tool:
        _log("HDR dovi_tool fallback: dovi_tool not found (generator bin/, legacy add-on root, or PATH)", xbmc.LOGWARNING)
        return False, "dovi_tool missing"

    rpu_fd, rpu_file = tempfile.mkstemp(suffix=".bin", prefix="trickplay_dovi_rpu_")
    os.close(rpu_fd)
    try:
        ffmpeg_cmd = _ffmpeg_demux_hevc_pipe_cmd(
            ffmpeg, local_path, max_sec=_DOVI_RPU_EXTRACT_SEC
        )
        extract_cmd = [dovi_tool, "extract-rpu", "-", "-o", rpu_file]
        ff_proc = None
        dt_proc = None
        try:
            ff_proc = subprocess.Popen(
                ffmpeg_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env, **subprocess_hide_window_kwargs(),
            )
            dt_proc = subprocess.Popen(
                extract_cmd,
                stdin=ff_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env, **subprocess_hide_window_kwargs(),
            )
            if ff_proc.stdout is not None:
                ff_proc.stdout.close()
            dt_proc.communicate(timeout=_DOVI_PROBE_TIMEOUT_SEC)
            ff_proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired) as exc:
            _log(f"HDR dovi_tool extract failed: {exc}", xbmc.LOGWARNING)
            return False, f"dovi_tool extract failed: {exc}"
        finally:
            close_process_pipes(dt_proc, ff_proc)

        if not os.path.isfile(rpu_file) or os.path.getsize(rpu_file) <= 0:
            if debug:
                _log(
                    f"HDR dovi_tool fallback: no RPU extracted for "
                    f"{os.path.basename(local_path)}"
                )
            return False, "no RPU extracted"

        info_cmd = [dovi_tool, "info", "-i", rpu_file, "-f", "0"]
        try:
            completed = subprocess.run(
                info_cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=30.0,
                env=env, **subprocess_hide_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _log(f"HDR dovi_tool info failed: {exc}", xbmc.LOGWARNING)
            return True, "dovi_tool RPU extracted (info unavailable)"

        profile = _dovi_profile_from_info_output(
            completed.stdout or completed.stderr or ""
        )
        reason = f"dovi_tool DOVI profile {profile}" if profile else "dovi_tool RPU extracted"
        if debug:
            _log(f"HDR detected via dovi_tool fallback: {reason}")
        return True, reason
    finally:
        try:
            os.remove(rpu_file)
        except OSError:
            pass


