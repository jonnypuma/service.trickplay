"""Install Pillow and generator ffmpeg/dovi_tool from settings."""

from __future__ import annotations

import xbmcgui

from script_common import _ADDON, _log
from generator_settings import GeneratorSettings, read_generator_settings
from hdr_ffmpeg_installer import (
    generator_install_tools_needed,
    install_tools_needed,
    prompt_and_install_generator_tools,
)
from kodi_platform import is_android
from pillow_installer import prompt_and_install_pillow, should_offer_pillow_download


def _install_tools_strings(settings: GeneratorSettings) -> dict[str, str]:
    return {
        "title": _ADDON.getLocalizedString(32131),
        "pillow_prompt_yes": _ADDON.getLocalizedString(32149),
        "pillow_progress_title": _ADDON.getLocalizedString(32150),
        "pillow_unsupported_message": _ADDON.getLocalizedString(32151),
        "pillow_failed_message": _ADDON.getLocalizedString(32152),
        "pillow_success_message": _ADDON.getLocalizedString(32153),
        "base_ffmpeg_prompt_yes": _ADDON.getLocalizedString(32125),
        "hdr_ffmpeg_prompt_yes": _ADDON.getLocalizedString(32099),
        "dovi_prompt_yes": _ADDON.getLocalizedString(32106),
        "prompt_no": _ADDON.getLocalizedString(32100),
        "download_yes": _ADDON.getLocalizedString(32105),
        "base_ffmpeg_progress_title": _ADDON.getLocalizedString(32126),
        "hdr_ffmpeg_progress_title": _ADDON.getLocalizedString(32101),
        "dovi_progress_title": _ADDON.getLocalizedString(32107),
        "ffmpeg_unsupported_message": _ADDON.getLocalizedString(
            32331 if is_android() else 32102
        ),
        "dovi_unsupported_message": _ADDON.getLocalizedString(32108),
        "base_ffmpeg_failed_message": _ADDON.getLocalizedString(32127),
        "hdr_ffmpeg_failed_message": _ADDON.getLocalizedString(32103),
        "dovi_failed_message": _ADDON.getLocalizedString(32109),
        "base_ffmpeg_success_message": _ADDON.getLocalizedString(32128),
        "hdr_ffmpeg_success_message": _ADDON.getLocalizedString(32104),
        "dovi_success_message": _ADDON.getLocalizedString(32110),
        "vulkan_prompt_yes": _ADDON.getLocalizedString(32118),
        "vulkan_success_message": _ADDON.getLocalizedString(32119),
        "jellyfin_upgrade_prompt_yes": _ADDON.getLocalizedString(32225),
        "jellyfin_upgrade_success_message": _ADDON.getLocalizedString(32226),
        "already_installed": _ADDON.getLocalizedString(32129),
    }

def _install_pillow_silent() -> bool:
    from pillow_installer import install_pillow, invalidate_pillow_cache

    if not should_offer_pillow_download():
        _log("Silent Pillow install: already available")
        return True
    ok, detail = install_pillow()
    invalidate_pillow_cache()
    _log(
        f"Silent Pillow install {'succeeded' if ok else 'failed'}: {detail}",
        xbmc.LOGINFO if ok else xbmc.LOGWARNING,
    )
    return ok


def _install_generator_tools_silent(settings: GeneratorSettings) -> bool:
    from hdr_ffmpeg_installer import install_dovi_tool, install_hdr_ffmpeg
    from thumb_cropper import invalidate_playback_ffmpeg_cache

    if not generator_install_tools_needed(
        hdr_tone_map_enabled=settings.hdr_tone_map,
        hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
        custom_ffmpeg_path=settings.ffmpeg_path,
    ):
        _log("Silent generator tools install: already available")
        return True

    ok_ff, detail_ff = install_hdr_ffmpeg()
    _log(
        f"Silent ffmpeg install {'succeeded' if ok_ff else 'failed'}: {detail_ff}",
        xbmc.LOGINFO if ok_ff else xbmc.LOGWARNING,
    )
    ok_dovi = True
    if settings.hdr_tone_map and settings.hdr_dovi_tool_fallback:
        ok_dovi, detail_dovi = install_dovi_tool()
        _log(
            f"Silent dovi_tool install {'succeeded' if ok_dovi else 'failed'}: {detail_dovi}",
            xbmc.LOGINFO if ok_dovi else xbmc.LOGWARNING,
        )
    invalidate_playback_ffmpeg_cache()
    return ok_ff and ok_dovi


def run_install_pillow_dialog(*, silent: bool = False) -> None:
    _log(f"run_install_pillow_dialog started (silent={silent})")
    if silent:
        _install_pillow_silent()
        return
    strings = _install_tools_strings(read_generator_settings())
    if not should_offer_pillow_download():
        xbmcgui.Dialog().notification(
            strings["title"],
            _ADDON.getLocalizedString(32185),
            xbmcgui.NOTIFICATION_INFO,
            4000,
        )
        return
    prompt_and_install_pillow(
        title=strings["title"],
        prompt_yes=strings["pillow_prompt_yes"],
        prompt_no=strings["prompt_no"],
        download_yes=strings["download_yes"],
        progress_title=strings["pillow_progress_title"],
        unsupported_message=strings["pillow_unsupported_message"],
        failed_message=strings["pillow_failed_message"],
        success_message=strings["pillow_success_message"],
    )
    try:
        from pillow_installer import invalidate_pillow_cache

        invalidate_pillow_cache()
    except ImportError:
        pass


def run_install_generator_tools_dialog(*, silent: bool = False) -> None:
    _log(f"run_install_generator_tools_dialog started (silent={silent})")
    settings = read_generator_settings()
    if silent:
        _install_generator_tools_silent(settings)
        return
    strings = _install_tools_strings(settings)
    if not generator_install_tools_needed(
        hdr_tone_map_enabled=settings.hdr_tone_map,
        hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
        custom_ffmpeg_path=settings.ffmpeg_path,
    ):
        xbmcgui.Dialog().notification(
            strings["title"],
            _ADDON.getLocalizedString(32186),
            xbmcgui.NOTIFICATION_INFO,
            4000,
        )
        return
    prompt_and_install_generator_tools(
        hdr_tone_map_enabled=settings.hdr_tone_map,
        hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
        custom_ffmpeg_path=settings.ffmpeg_path,
        title=strings["title"],
        base_ffmpeg_prompt_yes=strings["base_ffmpeg_prompt_yes"],
        hdr_ffmpeg_prompt_yes=strings["hdr_ffmpeg_prompt_yes"],
        dovi_prompt_yes=strings["dovi_prompt_yes"],
        prompt_no=strings["prompt_no"],
        download_yes=strings["download_yes"],
        base_ffmpeg_progress_title=strings["base_ffmpeg_progress_title"],
        hdr_ffmpeg_progress_title=strings["hdr_ffmpeg_progress_title"],
        dovi_progress_title=strings["dovi_progress_title"],
        ffmpeg_unsupported_message=strings["ffmpeg_unsupported_message"],
        dovi_unsupported_message=strings["dovi_unsupported_message"],
        base_ffmpeg_failed_message=strings["base_ffmpeg_failed_message"],
        hdr_ffmpeg_failed_message=strings["hdr_ffmpeg_failed_message"],
        dovi_failed_message=strings["dovi_failed_message"],
        base_ffmpeg_success_message=strings["base_ffmpeg_success_message"],
        hdr_ffmpeg_success_message=strings["hdr_ffmpeg_success_message"],
        dovi_success_message=strings["dovi_success_message"],
        vulkan_prompt_yes=strings["vulkan_prompt_yes"],
        vulkan_success_message=strings["vulkan_success_message"],
        jellyfin_upgrade_prompt_yes=strings["jellyfin_upgrade_prompt_yes"],
        jellyfin_upgrade_success_message=strings["jellyfin_upgrade_success_message"],
    )
    try:
        from thumb_cropper import invalidate_playback_ffmpeg_cache

        invalidate_playback_ffmpeg_cache()
    except ImportError:
        pass


def run_install_tools_dialog(
    *,
    from_playback_prompt: bool = False,
    silent: bool = False,
) -> None:
    _log(
        "run_install_tools_dialog started "
        f"(from_playback_prompt={from_playback_prompt}, silent={silent})"
    )
    settings = read_generator_settings()
    include_generator = (settings.enabled or settings.hdr_tone_map) and not is_android()
    if silent:
        _install_pillow_silent()
        if include_generator:
            _install_generator_tools_silent(settings)
        return
    strings = _install_tools_strings(settings)
    if not install_tools_needed(
        hdr_tone_map_enabled=settings.hdr_tone_map,
        hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
        custom_ffmpeg_path=settings.ffmpeg_path,
        include_generator_tools=include_generator,
    ):
        _log("Install tools: nothing needed")
        if not from_playback_prompt:
            xbmcgui.Dialog().notification(
                strings["title"],
                strings["already_installed"],
                xbmcgui.NOTIFICATION_INFO,
                4000,
            )
        return

    if should_offer_pillow_download():
        prompt_and_install_pillow(
            title=strings["title"],
            prompt_yes=strings["pillow_prompt_yes"],
            prompt_no=strings["prompt_no"],
            download_yes=strings["download_yes"],
            progress_title=strings["pillow_progress_title"],
            unsupported_message=strings["pillow_unsupported_message"],
            failed_message=strings["pillow_failed_message"],
            success_message=strings["pillow_success_message"],
        )

    if include_generator and generator_install_tools_needed(
        hdr_tone_map_enabled=settings.hdr_tone_map,
        hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
        custom_ffmpeg_path=settings.ffmpeg_path,
    ):
        prompt_and_install_generator_tools(
            hdr_tone_map_enabled=settings.hdr_tone_map,
            hdr_dovi_tool_fallback_enabled=settings.hdr_dovi_tool_fallback,
            custom_ffmpeg_path=settings.ffmpeg_path,
            title=strings["title"],
            base_ffmpeg_prompt_yes=strings["base_ffmpeg_prompt_yes"],
            hdr_ffmpeg_prompt_yes=strings["hdr_ffmpeg_prompt_yes"],
            dovi_prompt_yes=strings["dovi_prompt_yes"],
            prompt_no=strings["prompt_no"],
            download_yes=strings["download_yes"],
            base_ffmpeg_progress_title=strings["base_ffmpeg_progress_title"],
            hdr_ffmpeg_progress_title=strings["hdr_ffmpeg_progress_title"],
            dovi_progress_title=strings["dovi_progress_title"],
            ffmpeg_unsupported_message=strings["ffmpeg_unsupported_message"],
            dovi_unsupported_message=strings["dovi_unsupported_message"],
            base_ffmpeg_failed_message=strings["base_ffmpeg_failed_message"],
            hdr_ffmpeg_failed_message=strings["hdr_ffmpeg_failed_message"],
            dovi_failed_message=strings["dovi_failed_message"],
            base_ffmpeg_success_message=strings["base_ffmpeg_success_message"],
            hdr_ffmpeg_success_message=strings["hdr_ffmpeg_success_message"],
            dovi_success_message=strings["dovi_success_message"],
            vulkan_prompt_yes=strings["vulkan_prompt_yes"],
            vulkan_success_message=strings["vulkan_success_message"],
            jellyfin_upgrade_prompt_yes=strings["jellyfin_upgrade_prompt_yes"],
            jellyfin_upgrade_success_message=strings["jellyfin_upgrade_success_message"],
        )
    try:
        from pillow_installer import invalidate_pillow_cache
        from thumb_cropper import invalidate_playback_ffmpeg_cache

        invalidate_pillow_cache()
        invalidate_playback_ffmpeg_cache()
    except ImportError:
        pass


def run_convert_bif_dialog(
    *,
    silent: bool = False,
    target_path: str = "",
) -> None:
    """Convert existing .trickplay folders to .bif in parallel (keeps .trickplay)."""
    import os
    import xbmcvfs
    from bif_format import (
        bif_output_path_for_media,
        convert_batch_trickplay_to_bif,
        find_bif_for_media,
    )
    from generator_settings import (
        read_generator_settings,
        read_runtime_settings,
        resolve_library_roots,
    )
    from library_path_browse import browse_library_folder
    from pillow_installer import ensure_pillow_loaded
    from trickplay_generator import iter_library_videos
    from trickplay_resolver import (
        enrich_resolution,
        select_resolution,
        trickplay_root_for_media,
    )
    from vfs_paths import path_variants, vfs_is_dir

    title = _ADDON.getLocalizedString(32295) or "Convert .trickplay to .bif"
    if not ensure_pillow_loaded():
        if silent:
            _log("Silent convert_bif aborted: Pillow is not available", xbmc.LOGWARNING)
            return
        xbmcgui.Dialog().ok(
            title,
            "Pillow is required to crop sprite tiles into .bif files. "
            "Run Install preview tools first.",
        )
        return

    gen_settings = read_generator_settings()
    roots = (target_path.strip(),) if target_path.strip() else resolve_library_roots(gen_settings)
    library_path = roots[0] if roots else ""

    media_files: list[str] = []
    scan_targets: list[str] = []

    if silent:
        scan_targets = [r for r in roots if r and xbmcvfs.exists(r)]
        if not scan_targets:
            _log(
                f"Silent convert_bif aborted: target path missing or not found ({roots!r})",
                xbmc.LOGWARNING,
            )
            return
    else:
        options = [
            "Pick a movie or TV show folder",
            "Pick a single video file",
        ]
        if roots and any(xbmcvfs.exists(r) for r in roots):
            label_root = (
                f"{len(roots)} library folders"
                if len(roots) > 1
                else library_path
            )
            options.append(f"Entire library ({label_root})")
        else:
            options.append("Entire library folder (browse...)")

        choice = xbmcgui.Dialog().select(title, options)
        if choice < 0:
            return

        if choice == 0:
            chosen_dir = browse_library_folder(
                "Select movie or TV show folder",
                current=library_path,
            )
            if not chosen_dir:
                return
            scan_targets = [chosen_dir]
        elif choice == 1:
            chosen_file = xbmcgui.Dialog().browse(
                1,
                "Select video file",
                "",
                "",
                False,
                False,
                library_path or "",
            )
            if not chosen_file:
                return
            media_files = [str(chosen_file)]
            scan_targets = [str(chosen_file)]
        else:
            existing_roots = [r for r in roots if r and xbmcvfs.exists(r)]
            if not existing_roots:
                chosen_dir = browse_library_folder(title, current=library_path)
                if not chosen_dir:
                    return
                existing_roots = [chosen_dir]
            scan_targets = existing_roots

    scan_target = ", ".join(scan_targets)
    runtime = read_runtime_settings()
    progress = None if silent else xbmcgui.DialogProgress()
    if progress is not None:
        progress.create(title, f"Scanning {scan_target}...")

    def _is_cancelled() -> bool:
        return bool(progress is not None and progress.iscanceled())

    if not media_files:
        try:
            seen_media: set[str] = set()
            for target in scan_targets:
                for path in iter_library_videos(target, should_cancel=_is_cancelled):
                    if path not in seen_media:
                        seen_media.add(path)
                        media_files.append(path)
        except Exception as exc:
            if progress is not None:
                progress.close()
                xbmcgui.Dialog().ok(title, f"Library scan failed: {exc}")
            else:
                _log(f"Silent convert_bif scan failed: {exc}", xbmc.LOGERROR)
            return

    candidates: list[tuple[str, object, str]] = []
    for idx, media in enumerate(media_files):
        if _is_cancelled():
            if progress is not None:
                progress.close()
            return
        if progress is not None and idx % 20 == 0:
            progress.update(
                int(idx * 100 / max(len(media_files), 1)),
                f"Checking sidecars ({idx}/{len(media_files)})...",
            )
        if find_bif_for_media(media, runtime.preferred_width):
            continue
        for variant in path_variants(media):
            tp_root = trickplay_root_for_media(variant)
            if not vfs_is_dir(tp_root):
                continue
            res = select_resolution(
                tp_root,
                runtime.preferred_width,
                preferred_interval_ms=runtime.interval_ms,
                interval_preference=runtime.interval_preference,
            )
            if res is None:
                continue
            enriched = enrich_resolution(
                res,
                0,
                res.interval_ms,
                auto_tile_grid=runtime.auto_tile_grid,
                manual_tile_grid=runtime.manual_tile_grid,
                probe_last_tile=False,
            )
            if enriched.is_usable:
                out_path = bif_output_path_for_media(variant, enriched.width)
                candidates.append((media, enriched, out_path))
                break

    if not candidates:
        if progress is not None:
            progress.close()
            xbmcgui.Dialog().ok(
                title,
                "No unconverted .trickplay sidecars found under the selected folder.",
            )
        else:
            _log(f"Silent convert_bif: no unconverted .trickplay sidecars under {scan_target}")
        return

    def _on_progress(done: int, total: int, name: str) -> None:
        if progress is not None:
            progress.update(
                int(done * 100 / max(total, 1)),
                f"Converting ({done}/{total}): {name}",
            )

    converted, failed, cancelled = convert_batch_trickplay_to_bif(
        candidates,
        should_cancel=_is_cancelled,
        on_progress=_on_progress,
    )

    if progress is not None:
        progress.close()
        status = "Cancelled. " if cancelled else ""
        xbmcgui.Dialog().ok(
            title,
            f"{status}Converted {converted} file(s) to .bif ({failed} failed).\n"
            "Original .trickplay folders were kept intact.",
        )
    else:
        _log(
            f"Silent convert_bif complete: converted={converted} failed={failed} "
            f"cancelled={cancelled} target={scan_target}"
        )


def run_cleanup_orphans_dialog(
    *,
    silent: bool = False,
    target_path: str = "",
) -> None:
    """Scan and remove orphaned .bif files and .trickplay folders without a matching video."""
    import os
    import xbmcvfs
    from generator_settings import read_generator_settings, resolve_library_roots
    from library_path_browse import browse_library_folder
    from orphan_cleanup import (
        OrphanScanResult,
        delete_orphaned_sidecars,
        scan_orphaned_sidecars,
    )

    title = _ADDON.getLocalizedString(32303) or "Clean orphaned sidecars"
    gen_settings = read_generator_settings()
    roots = (target_path.strip(),) if target_path.strip() else resolve_library_roots(gen_settings)
    library_path = roots[0] if roots else ""

    if silent:
        scan_targets = [r for r in roots if r and xbmcvfs.exists(r)]
        if not scan_targets:
            _log(
                f"Silent cleanup_orphans aborted: target path missing ({roots!r})",
                xbmc.LOGWARNING,
            )
            return
    else:
        options = ["Pick a movie or TV show folder"]
        if roots and any(xbmcvfs.exists(r) for r in roots):
            label_root = (
                f"{len(roots)} library folders"
                if len(roots) > 1
                else library_path
            )
            options.append(f"Entire library ({label_root})")
        else:
            options.append("Entire library folder (browse...)")
        choice = xbmcgui.Dialog().select(title, options)
        if choice < 0:
            return
        if choice == 0:
            chosen = browse_library_folder(
                "Select movie or TV show folder",
                current=library_path,
            )
            if not chosen:
                return
            scan_targets = [chosen]
        else:
            existing_roots = [r for r in roots if r and xbmcvfs.exists(r)]
            if not existing_roots:
                chosen = browse_library_folder(title, current=library_path)
                if not chosen:
                    return
                existing_roots = [chosen]
            scan_targets = existing_roots

    scan_target = ", ".join(scan_targets)
    progress = None if silent else xbmcgui.DialogProgress()
    if progress is not None:
        progress.create(title, f"Scanning {scan_target}...")

    def _is_cancelled() -> bool:
        return bool(progress is not None and progress.iscanceled())

    def _on_scan(dirs: int, found: int) -> None:
        if progress is not None:
            progress.update(0, f"Scanned {dirs} folder(s); {found} orphan(s) found...")

    scan = OrphanScanResult()
    for target in scan_targets:
        part = scan_orphaned_sidecars(
            target,
            should_cancel=_is_cancelled,
            on_progress=_on_scan,
        )
        scan.orphan_bifs.extend(part.orphan_bifs)
        scan.orphan_trickplay_dirs.extend(part.orphan_trickplay_dirs)
        scan.scanned_dirs += part.scanned_dirs
        if part.cancelled:
            scan.cancelled = True
            break
    if progress is not None:
        progress.close()

    if scan.cancelled:
        return
    if scan.total_count == 0:
        if silent:
            _log(
                f"Silent cleanup_orphans: no orphans in {scan.scanned_dirs} folder(s) under {scan_target}"
            )
        else:
            xbmcgui.Dialog().ok(
                title,
                f"No orphaned .bif files or .trickplay folders found "
                f"(scanned {scan.scanned_dirs} folder(s)).",
            )
        return

    if not silent:
        sample = [
            os.path.basename(p)
            for p in (scan.orphan_bifs + scan.orphan_trickplay_dirs)[:8]
        ]
        sample_lines = "\n".join(f"- {name}" for name in sample)
        extra = scan.total_count - len(sample)
        if extra > 0:
            sample_lines += f"\n...and {extra} more"
        confirm_msg = (
            f"Found {len(scan.orphan_bifs)} orphaned .bif file(s) and "
            f"{len(scan.orphan_trickplay_dirs)} orphaned .trickplay folder(s).\n\n"
            f"{sample_lines}\n\nDelete these orphaned sidecars?"
        )
        if not xbmcgui.Dialog().yesno(title, confirm_msg):
            return

    del_progress = None if silent else xbmcgui.DialogProgress()
    if del_progress is not None:
        del_progress.create(title, "Removing orphaned sidecars...")

    def _del_cancelled() -> bool:
        return bool(del_progress is not None and del_progress.iscanceled())

    def _on_del(done: int, total: int, name: str) -> None:
        if del_progress is not None:
            del_progress.update(
                int(done * 100 / max(total, 1)),
                f"Removing ({done}/{total}): {name}",
            )

    del_bifs, del_dirs, failed = delete_orphaned_sidecars(
        scan,
        should_cancel=_del_cancelled,
        on_progress=_on_del,
    )
    if del_progress is not None:
        del_progress.close()
        xbmcgui.Dialog().ok(
            title,
            f"Removed {del_bifs} orphaned .bif file(s) and "
            f"{del_dirs} orphaned .trickplay folder(s) ({failed} failed).",
        )
    else:
        _log(
            f"Silent cleanup_orphans complete: removed_bifs={del_bifs} "
            f"removed_dirs={del_dirs} failed={failed} target={scan_target}"
        )

