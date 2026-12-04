"""Addon settings for the trickplay generator."""

from __future__ import annotations

from dataclasses import dataclass

try:
    import xbmcaddon
except ImportError:  # pragma: no cover
    xbmcaddon = None  # type: ignore[assignment]

from generator_extract_modes import EXTRACT_MODE_FAST, normalize_extract_mode
from grid_settings import GRID_PRESET_AUTO, display_grid_uses_folder, resolve_grid_preset
from settings_cache import get_cached
from trickplay_resolver import normalize_interval_preference, parse_manual_tile_grid

OUTPUT_FORMAT_TRICKPLAY = "trickplay"
OUTPUT_FORMAT_BIF = "bif"
OUTPUT_FORMAT_BOTH = "both"
_VALID_OUTPUT_FORMATS = frozenset(
    {OUTPUT_FORMAT_TRICKPLAY, OUTPUT_FORMAT_BIF, OUTPUT_FORMAT_BOTH}
)


@dataclass(frozen=True)
class RuntimeSettings:
    interval_ms: int = 10000
    interval_preference: str = "preferred"
    preferred_width: int = 320
    debug_logging: bool = False
    preview_hold_seconds: int = 4
    auto_tile_grid: bool = True
    manual_tile_grid: str = "10x10"


@dataclass(frozen=True)
class GeneratorSettings:
    enabled: bool = False
    while_idle: bool = False
    idle_recent_only: bool = False
    idle_recent_days: int = 14
    on_library_update: bool = False
    on_library_update_while_idle: bool = True
    overwrite_existing: bool = False
    extract_mode: str = EXTRACT_MODE_FAST
    fps_batch_timeout_cap_sec: int = 900
    stop_on_failure: bool = False
    batch_background: bool = False
    hdr_tone_map: bool = False
    hdr_dovi_tool_fallback: bool = False
    skip_dv_profile_5: bool = False
    hw_decode: bool = False
    hw_decode_cuda: bool = False
    ffmpeg_path: str = ""
    library_path: str = ""
    tile_width: int = 320
    interval_ms: int = 10000
    grid: str = "10x10"
    output_format: str = OUTPUT_FORMAT_TRICKPLAY
    auto_convert_bif: bool = False
    debug: bool = False


def _addon() -> xbmcaddon.Addon | None:
    if xbmcaddon is None:
        return None
    try:
        return xbmcaddon.Addon("service.trickplay")
    except RuntimeError:
        return None


def _setting_bool(
    setting_id: str,
    default: bool,
    *,
    addon: xbmcaddon.Addon | None = None,
) -> bool:
    addon = addon if addon is not None else _addon()
    if addon is None:
        return default
    try:
        return addon.getSettingBool(setting_id)
    except (RuntimeError, TypeError, ValueError):
        pass
    try:
        raw = addon.getSettingString(setting_id)
        if not raw:
            return default
        return raw.strip().lower() in ("true", "1", "yes", "on")
    except (RuntimeError, TypeError, ValueError):
        return default


def _setting_int(
    setting_id: str,
    default: int,
    *,
    addon: xbmcaddon.Addon | None = None,
) -> int:
    addon = addon if addon is not None else _addon()
    if addon is None:
        return default
    try:
        return int(addon.getSettingInt(setting_id))
    except (TypeError, ValueError, RuntimeError):
        pass
    try:
        raw = addon.getSettingString(setting_id)
        return int(raw)
    except (TypeError, ValueError, RuntimeError):
        return default


def _setting_string(
    setting_id: str,
    default: str,
    *,
    addon: xbmcaddon.Addon | None = None,
) -> str:
    addon = addon if addon is not None else _addon()
    if addon is None:
        return default
    try:
        value = addon.getSettingString(setting_id)
    except (TypeError, ValueError, RuntimeError):
        return default
    return value if value else default


def _legacy_display_grid_mode(
    addon: xbmcaddon.Addon | None = None,
) -> str | None:
    """Map removed settings to display_tile_grid values; None if unavailable."""
    addon = addon if addon is not None else _addon()
    if addon is None:
        return None
    try:
        if addon.getSettingString("display_tile_grid"):
            return None
    except (TypeError, ValueError, RuntimeError):
        pass

    auto = _setting_bool("auto_tile_calculation", True, addon=addon)
    if auto:
        return GRID_PRESET_AUTO

    preset = _setting_string("display_tile_grid_preset", "", addon=addon)
    if preset:
        return preset

    manual = _setting_string("manual_tile_grid", "", addon=addon)
    if manual and parse_manual_tile_grid(manual):
        parsed = parse_manual_tile_grid(manual)
        if parsed:
            return f"{parsed[0]}x{parsed[1]}"
    return "10x10"


def _load_display_grid_settings(
    addon: xbmcaddon.Addon | None = None,
) -> tuple[bool, str]:
    """Return (use_folder_grid, manual_grid_string)."""
    addon = addon if addon is not None else _addon()
    mode = _setting_string("display_tile_grid", "", addon=addon)
    if not mode:
        legacy = _legacy_display_grid_mode(addon=addon)
        mode = legacy if legacy else GRID_PRESET_AUTO

    custom = _setting_string("display_tile_grid_custom", "10x10", addon=addon)
    if display_grid_uses_folder(mode):
        return True, "10x10"
    return False, resolve_grid_preset(mode, custom, "10x10")


def read_display_grid_settings() -> tuple[bool, str]:
    return get_cached("display_grid", _load_display_grid_settings)


def _load_runtime_settings(
    addon: xbmcaddon.Addon | None = None,
) -> RuntimeSettings:
    addon = addon if addon is not None else _addon()
    auto_tile_grid, manual_tile_grid = _load_display_grid_settings(addon=addon)
    return RuntimeSettings(
        interval_ms=max(_setting_int("interval_ms", 10000, addon=addon), 1000),
        interval_preference=normalize_interval_preference(
            _setting_string("interval_preference", "preferred", addon=addon)
        ),
        preferred_width=max(_setting_int("preferred_width", 320, addon=addon), 120),
        debug_logging=_setting_bool("debug_logging", False, addon=addon),
        preview_hold_seconds=max(
            _setting_int("preview_hold_seconds", 4, addon=addon), 0
        ),
        auto_tile_grid=auto_tile_grid,
        manual_tile_grid=manual_tile_grid,
    )


def read_runtime_settings() -> RuntimeSettings:
    return get_cached("runtime", _load_runtime_settings)


def _read_overwrite_existing(addon: xbmcaddon.Addon | None = None) -> bool:
    return _setting_bool("generator_overwrite_existing", False, addon=addon)


def _read_extract_mode(addon: xbmcaddon.Addon | None = None) -> str:
    mode = _setting_string("generator_extract_mode", "", addon=addon)
    normalized = mode.strip().lower()
    if normalized in (
        "accurate",
        "fast",
        "fast_seek",
        "batch_seeks",
        "experimental",
    ):
        return normalize_extract_mode(normalized)
    legacy_fast = _setting_bool("generator_fast_extract", True, addon=addon)
    return normalize_extract_mode("", legacy_fast=legacy_fast)


def _read_output_format(addon: xbmcaddon.Addon | None = None) -> str:
    raw = _setting_string(
        "generator_output_format", OUTPUT_FORMAT_TRICKPLAY, addon=addon
    )
    normalized = raw.strip().lower()
    if normalized in _VALID_OUTPUT_FORMATS:
        return normalized
    return OUTPUT_FORMAT_TRICKPLAY


def _load_generator_settings() -> GeneratorSettings:
    addon = _addon()
    preset = _setting_string("generator_tile_grid_preset", "10x10", addon=addon)
    custom = _setting_string("generator_tile_grid_custom", "10x10", addon=addon)
    runtime = _load_runtime_settings(addon=addon)
    return GeneratorSettings(
        enabled=_setting_bool("generator_enabled", False, addon=addon),
        while_idle=_setting_bool("generator_while_idle", False, addon=addon),
        idle_recent_only=_setting_bool(
            "generator_idle_recent_only", False, addon=addon
        ),
        idle_recent_days=min(
            max(_setting_int("generator_idle_recent_days", 14, addon=addon), 1),
            90,
        ),
        on_library_update=_setting_bool(
            "generator_on_library_update", False, addon=addon
        ),
        on_library_update_while_idle=_setting_bool(
            "generator_on_library_update_while_idle", True, addon=addon
        ),
        overwrite_existing=_read_overwrite_existing(addon=addon),
        extract_mode=_read_extract_mode(addon=addon),
        fps_batch_timeout_cap_sec=min(
            max(_setting_int("generator_fps_batch_timeout_cap", 900, addon=addon), 180),
            3600,
        ),
        stop_on_failure=_setting_bool(
            "generator_stop_on_failure", False, addon=addon
        ),
        batch_background=_setting_bool(
            "generator_batch_background", False, addon=addon
        ),
        hdr_tone_map=_setting_bool("generator_hdr_tone_map", False, addon=addon),
        hdr_dovi_tool_fallback=_setting_bool(
            "generator_hdr_dovi_tool_fallback", False, addon=addon
        ),
        skip_dv_profile_5=_setting_bool(
            "generator_skip_dv_profile_5", False, addon=addon
        ),
        hw_decode=_setting_bool("generator_hw_decode", False, addon=addon),
        hw_decode_cuda=_setting_bool(
            "generator_hw_decode_cuda", False, addon=addon
        ),
        ffmpeg_path=_setting_string("generator_ffmpeg_path", "", addon=addon).strip(),
        library_path=_setting_string("generator_library_path", "", addon=addon).strip(),
        tile_width=runtime.preferred_width,
        interval_ms=max(_setting_int("generator_interval_ms", 10000, addon=addon), 1000),
        grid=resolve_grid_preset(preset, custom, "10x10"),
        output_format=_read_output_format(addon=addon),
        auto_convert_bif=_setting_bool("auto_convert_bif", False, addon=addon),
        debug=runtime.debug_logging,
    )


def read_generator_settings() -> GeneratorSettings:
    return get_cached("generator", _load_generator_settings)


def save_generator_library_path(path: str) -> None:
    """Persist library folder immediately (e.g. after batch browse dialog)."""
    addon = _addon()
    if addon is None:
        return
    cleaned = path.strip()
    try:
        addon.setSettingString("generator_library_path", cleaned)
    except (RuntimeError, TypeError, ValueError):
        return
    from settings_cache import invalidate_settings_cache

    invalidate_settings_cache()


def save_generator_ffmpeg_path(path: str) -> None:
    """Persist auto-installed or selected generator ffmpeg root."""
    addon = _addon()
    if addon is None:
        return
    cleaned = path.strip()
    try:
        addon.setSettingString("generator_ffmpeg_path", cleaned)
    except (RuntimeError, TypeError, ValueError):
        return
    from settings_cache import invalidate_settings_cache

    invalidate_settings_cache()


def apply_weak_device_generator_preset() -> dict[str, str]:
    """Apply Fast seek and turn off expensive generator options for weak boxes."""
    from generator_extract_modes import EXTRACT_MODE_FAST_SEEK

    addon = _addon()
    applied = {
        "extract_mode": EXTRACT_MODE_FAST_SEEK,
        "hdr_tone_map": "false",
        "hw_decode": "false",
    }
    if addon is None:
        return applied

    def _set_string(setting_id: str, value: str) -> None:
        try:
            addon.setSettingString(setting_id, value)
        except (RuntimeError, TypeError, ValueError, AttributeError):
            try:
                addon.setSetting(setting_id, value)
            except (RuntimeError, TypeError, ValueError, AttributeError):
                pass

    def _set_bool(setting_id: str, value: bool) -> None:
        try:
            addon.setSettingBool(setting_id, value)
        except (RuntimeError, TypeError, ValueError, AttributeError):
            _set_string(setting_id, "true" if value else "false")

    _set_string("generator_extract_mode", EXTRACT_MODE_FAST_SEEK)
    _set_bool("generator_hdr_tone_map", False)
    _set_bool("generator_hdr_dovi_tool_fallback", False)
    _set_bool("generator_hw_decode", False)
    _set_bool("generator_hw_decode_cuda", False)
    from settings_cache import invalidate_settings_cache

    invalidate_settings_cache()
    return applied
