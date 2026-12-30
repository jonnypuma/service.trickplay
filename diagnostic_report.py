"""Write a redacted, support-friendly Trickplay diagnostic report."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import xbmcaddon
import xbmcvfs

from addon_health import (
    collect_addon_health,
    collect_playback_telemetry,
    format_health_report,
)
from generator_worker import GeneratorState
from thumb_cropper import preview_cache_stats

REPORT_PATH = "special://profile/addon_data/service.trickplay/diagnostic-report.txt"


def _local_report_path() -> str:
    return xbmcvfs.translatePath(REPORT_PATH)


def write_diagnostic_report() -> str:
    """Write diagnostics without passwords, credentials, or full media paths."""
    try:
        addon_version = xbmcaddon.Addon("service.trickplay").getAddonInfo("version")
        if not isinstance(addon_version, str) or not addon_version:
            addon_version = "unknown"
    except (AttributeError, RuntimeError):
        addon_version = "unknown"
    health = collect_addon_health()
    try:
        from generator_settings import read_generator_settings, resolve_library_roots
        from vfs_paths import parse_path_mount_map

        settings = read_generator_settings()
        generator_summary = {
            "enabled": bool(settings.enabled),
            "while_idle": bool(settings.while_idle),
            "idle_recent_only": bool(settings.idle_recent_only),
            "extract_mode": str(settings.extract_mode),
            "output_format": str(getattr(settings, "output_format", "trickplay")),
            "auto_convert_bif": bool(getattr(settings, "auto_convert_bif", False)),
            "library_root_count": len(resolve_library_roots(settings)),
            "use_kodi_video_sources": bool(
                getattr(settings, "use_kodi_video_sources", False)
            ),
            "schedule_enabled": bool(getattr(settings, "schedule_enabled", False)),
            "low_priority_subprocesses": bool(
                getattr(settings, "low_priority_subprocesses", True)
            ),
            "mount_map_entries": len(
                parse_path_mount_map(getattr(settings, "path_mount_map", ""))
            ),
            "tile_width": int(settings.tile_width),
            "grid": str(settings.grid),
            "interval_ms": int(settings.interval_ms),
        }
    except (AttributeError, RuntimeError, TypeError, ValueError):
        generator_summary = {}

    try:
        from generator_settings import read_jellyfin_settings

        jellyfin = read_jellyfin_settings()
        jellyfin_summary = {
            "enabled": bool(jellyfin.enabled),
            "server_set": bool(jellyfin.server),
            "api_key_set": bool(jellyfin.api_key),
        }
    except (AttributeError, RuntimeError, TypeError, ValueError):
        jellyfin_summary = {}

    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "addon_version": addon_version,
        "health": format_health_report(health),
        "playback_telemetry": collect_playback_telemetry(),
        "generator": generator_summary,
        "jellyfin": jellyfin_summary,
        "cache": preview_cache_stats(),
        "worker_states": [state.value for state in GeneratorState],
        "privacy": "Media paths, credentials, and network URLs are intentionally omitted.",
    }
    path = _local_report_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    return path
