"""Download and install HDR-capable ffmpeg for trickplay generation."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from typing import Callable

import xbmc
import xbmcaddon
import xbmcvfs

from ffmpeg_tools import (
    _layout_from_root,
    _local_path,
    _path_is_executable_file,
    addon_ffmpeg_install_roots,
    build_generator_subprocess_env,
    default_dovi_tool_bin_dir,
    default_install_root,
    identify_ffmpeg_build,
    invalidate_generator_ffmpeg_cache,
    migrate_legacy_dovi_tool_if_needed,
    subprocess_hide_window_kwargs,
)
from hdr_tone_map import (
    _TONEMAP_MODE_LIBPLACEBO,
    _TONEMAP_MODE_ZSCALE,
    detect_tonemap_support,
    ffmpeg_has_libplacebo,
    find_dovi_tool,
    probe_vulkan_available,
)
from kodi_platform import is_android

# Primary: jellyfin-ffmpeg portable builds (VA-API/Vulkan/libplacebo/zscale).
# https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v8.1.2-2
# Flat archive layout: ffmpeg(+.exe) and ffprobe(+.exe) at archive root (no bin/lib).
_JELLYFIN_RELEASE = "v8.1.2-2"
_JELLYFIN_BASE = (
    f"https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/{_JELLYFIN_RELEASE}/"
)
_JELLYFIN_LINUX64_URL = (
    f"{_JELLYFIN_BASE}jellyfin-ffmpeg_8.1.2-2_portable_linux64-gpl.tar.xz"
)
_JELLYFIN_LINUXARM64_URL = (
    f"{_JELLYFIN_BASE}jellyfin-ffmpeg_8.1.2-2_portable_linuxarm64-gpl.tar.xz"
)
_JELLYFIN_WIN64_URL = (
    f"{_JELLYFIN_BASE}jellyfin-ffmpeg_8.1.2-2_portable_win64-clang-gpl.zip"
)
_JELLYFIN_WINARM64_URL = (
    f"{_JELLYFIN_BASE}jellyfin-ffmpeg_8.1.2-2_portable_winarm64-clang-gpl.zip"
)

# Legacy fallbacks (kept until jellyfin-ffmpeg is confirmed on all targets).
# BtbN builds (autobuild-2026-06-13-13-31) — Linux zscale; Win ARM64 zscale only.
_BTBN_LINUX64_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "autobuild-2026-06-13-13-31/"
    "ffmpeg-n8.1.1-13-g83e8541aa6-linux64-gpl-8.1.tar.xz"
)
_BTBN_LINUXARM64_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "autobuild-2026-06-13-13-31/"
    "ffmpeg-n8.1.1-13-g83e8541aa6-linuxarm64-gpl-8.1.tar.xz"
)
# Windows x64: Gyan CODEX full build (static; zscale + libplacebo + Vulkan).
_GYAN_WIN64_URL = (
    "https://github.com/GyanD/codexffmpeg/releases/download/8.1.1/"
    "ffmpeg-8.1.1-full_build.zip"
)
_BTBN_WINARM64_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "autobuild-2026-06-13-13-31/"
    "ffmpeg-n8.1.1-13-g83e8541aa6-winarm64-gpl-8.1.zip"
)

# Pinned dovi_tool builds (2.3.2).
_DOVI_LINUX64_URL = (
    "https://github.com/quietvoid/dovi_tool/releases/download/2.3.2/"
    "dovi_tool-2.3.2-x86_64-unknown-linux-musl.tar.gz"
)
_DOVI_LINUXARM64_URL = (
    "https://github.com/quietvoid/dovi_tool/releases/download/2.3.2/"
    "dovi_tool-2.3.2-aarch64-unknown-linux-musl.tar.gz"
)
_DOVI_WIN64_URL = (
    "https://github.com/quietvoid/dovi_tool/releases/download/2.3.2/"
    "dovi_tool-2.3.2-x86_64-pc-windows-msvc.zip"
)
_DOVI_WINARM64_URL = (
    "https://github.com/quietvoid/dovi_tool/releases/download/2.3.2/"
    "dovi_tool-2.3.2-aarch64-pc-windows-msvc.zip"
)


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay.generator] {message}", level)


# NuGet Vulkan.Loader redistributable (vulkan-1.dll, win-x64).
_VULKAN_LOADER_NUGET_URL = "https://www.nuget.org/api/v2/package/Vulkan.Loader/1.3.296.0"
_VULKAN_DLL_NAME = "vulkan-1.dll"


def _env_for_layout(lib_dir: str | None, ffmpeg: str | None = None) -> dict[str, str]:
    bin_dir = None
    if ffmpeg:
        bin_dir = os.path.dirname(_local_path(ffmpeg) or ffmpeg)
    return build_generator_subprocess_env(lib_dir, bin_dir)


def default_dovi_tool_install_root() -> str:
    return default_dovi_tool_bin_dir()


def _count_shared_libs(lib_dir: str | None) -> int:
    if not lib_dir:
        return 0
    local = _local_path(lib_dir)
    if not local or not os.path.isdir(local):
        return 0
    count = 0
    for name in os.listdir(local):
        lower = name.lower()
        if lower.endswith(".dll"):
            count += 1
        elif ".so" in lower:
            count += 1
    return count


def _persist_generator_ffmpeg_path(install_root: str) -> None:
    try:
        from generator_settings import save_generator_ffmpeg_path

        save_generator_ffmpeg_path(install_root)
    except ImportError:
        pass


def _system_vulkan_dll_path() -> str | None:
    if not sys.platform.startswith("win"):
        return None
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    for sub in ("System32", "SysWOW64"):
        candidate = os.path.join(system_root, sub, _VULKAN_DLL_NAME)
        if os.path.isfile(candidate):
            return candidate
    return None


def _find_vulkan_dll_in_zip(zf: zipfile.ZipFile) -> str | None:
    for name in zf.namelist():
        if name.replace("\\", "/").endswith(f"runtimes/win-x64/native/{_VULKAN_DLL_NAME}"):
            return name
        if os.path.basename(name).lower() == _VULKAN_DLL_NAME:
            return name
    return None


def install_windows_vulkan_loader(
    bin_dir: str,
    *,
    progress: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Install vulkan-1.dll beside ffmpeg on Windows when the system loader is missing."""
    if not sys.platform.startswith("win"):
        return True, "not required"

    local_bin = _local_path(bin_dir) or bin_dir
    dest = os.path.join(local_bin, _VULKAN_DLL_NAME)
    if os.path.isfile(dest):
        return True, "already installed"

    system_dll = _system_vulkan_dll_path()
    if system_dll:
        try:
            shutil.copy2(system_dll, dest)
            _log(f"Copied {_VULKAN_DLL_NAME} from {system_dll}")
            return True, "copied from Windows System32"
        except OSError as exc:
            _log(f"Could not copy system Vulkan loader: {exc}", xbmc.LOGWARNING)

    temp_dir = tempfile.mkdtemp(prefix="trickplay_vulkan_dl_")
    archive_path = os.path.join(temp_dir, "Vulkan.Loader.nupkg")
    try:
        if progress:
            progress(0, "Downloading Vulkan loader…")
        _log(f"Downloading Vulkan loader from {_VULKAN_LOADER_NUGET_URL}")
        _download_file(
            _VULKAN_LOADER_NUGET_URL,
            archive_path,
            progress=progress,
            should_cancel=should_cancel,
        )
        if should_cancel and should_cancel():
            return False, "cancelled"
        with zipfile.ZipFile(archive_path, "r") as zf:
            member = _find_vulkan_dll_in_zip(zf)
            if not member:
                return False, "vulkan-1.dll not found in Vulkan.Loader package"
            os.makedirs(local_bin, exist_ok=True)
            with zf.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        _log(f"Installed {_VULKAN_DLL_NAME} at {dest}")
        return True, "downloaded Vulkan loader"
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, RuntimeError) as exc:
        return False, str(exc)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def should_offer_vulkan_loader_download(
    hdr_tone_map_enabled: bool,
    custom_ffmpeg_path: str = "",
) -> bool:
    if not hdr_tone_map_enabled or not sys.platform.startswith("win"):
        return False
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, env = resolve_generator_ffmpeg_tools(custom_ffmpeg_path)
    if not ffmpeg or probe_vulkan_available(ffmpeg, env):
        return False
    bin_dir = os.path.dirname(_local_path(ffmpeg) or ffmpeg)
    dest = os.path.join(bin_dir, _VULKAN_DLL_NAME)
    return not os.path.isfile(dest)


def prompt_and_install_vulkan_loader(
    *,
    hdr_tone_map_enabled: bool,
    custom_ffmpeg_path: str = "",
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    failed_message: str,
    success_message: str,
) -> bool:
    if not should_offer_vulkan_loader_download(hdr_tone_map_enabled, custom_ffmpeg_path):
        return True

    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, _ = resolve_generator_ffmpeg_tools(custom_ffmpeg_path)
    if not ffmpeg:
        return True

    xbmcgui = __import__("xbmcgui")
    bin_dir = os.path.dirname(_local_path(ffmpeg) or ffmpeg)
    if not xbmcgui.Dialog().yesno(
        title,
        prompt_yes % bin_dir,
        nolabel=prompt_no,
        yeslabel=download_yes,
    ):
        _log("Vulkan loader download declined", xbmc.LOGWARNING)
        return True

    monitor = xbmc.Monitor()
    progress = xbmcgui.DialogProgress()
    progress.create(progress_title, "Starting…")
    cancelled = False

    def _should_cancel() -> bool:
        nonlocal cancelled
        if monitor.abortRequested() or progress.iscanceled():
            cancelled = True
            return True
        return False

    def _progress(percent: int, line: str) -> None:
        if _should_cancel():
            return
        progress.update(percent, line)

    try:
        ok, detail = install_windows_vulkan_loader(
            bin_dir,
            progress=_progress,
            should_cancel=_should_cancel,
        )
    finally:
        progress.close()

    if cancelled:
        return True

    if ok:
        invalidate_generator_ffmpeg_cache()
        try:
            from hdr_tone_map import invalidate_tonemap_support_cache

            invalidate_tonemap_support_cache()
        except ImportError:
            pass
        xbmcgui.Dialog().notification(title, success_message % detail, xbmcgui.NOTIFICATION_INFO, 5000)
        return True

    xbmcgui.Dialog().ok(title, failed_message % detail)
    return True


def _ffmpeg_download_candidates_for_platform() -> list[tuple[str, str]]:
    """Ordered (url, label) list: jellyfin-ffmpeg first, then legacy fallbacks."""
    if is_android():
        return []  # Linux builds do not run on Android.
    machine = platform.machine().lower()
    if sys.platform.startswith("win"):
        if machine in ("aarch64", "arm64"):
            return [
                (_JELLYFIN_WINARM64_URL, "jellyfin-ffmpeg portable winarm64"),
                (_BTBN_WINARM64_URL, "BtbN gpl-8.1 winarm64 (fallback)"),
            ]
        return [
            (_JELLYFIN_WIN64_URL, "jellyfin-ffmpeg portable win64"),
            (_GYAN_WIN64_URL, "Gyan full 8.1.1 (fallback)"),
        ]
    if machine in ("aarch64", "arm64"):
        return [
            (_JELLYFIN_LINUXARM64_URL, "jellyfin-ffmpeg portable linuxarm64"),
            (_BTBN_LINUXARM64_URL, "BtbN gpl-8.1 linuxarm64 (fallback)"),
        ]
    if machine in ("x86_64", "amd64"):
        return [
            (_JELLYFIN_LINUX64_URL, "jellyfin-ffmpeg portable linux64"),
            (_BTBN_LINUX64_URL, "BtbN gpl-8.1 linux64 (fallback)"),
        ]
    # i686/i386: no jellyfin portable; keep BtbN if we ever map one (none today).
    return []


def _ffmpeg_download_url_for_platform() -> str | None:
    """Primary download URL for this platform (jellyfin-ffmpeg when available)."""
    candidates = _ffmpeg_download_candidates_for_platform()
    return candidates[0][0] if candidates else None


def _dovi_tool_download_url_for_platform() -> str | None:
    if is_android():
        return None
    machine = platform.machine().lower()
    if sys.platform.startswith("win"):
        if machine in ("aarch64", "arm64"):
            return _DOVI_WINARM64_URL
        return _DOVI_WIN64_URL
    if machine in ("aarch64", "arm64"):
        return _DOVI_LINUXARM64_URL
    if machine in ("x86_64", "amd64", "i686", "i386"):
        return _DOVI_LINUX64_URL
    return None


def _tonemap_mode_for_layout(
    ffmpeg: str,
    ffprobe: str,
    lib_dir: str | None,
    *,
    use_cache: bool = True,
) -> str:
    if not _path_is_executable_file(ffmpeg):
        return "none"
    local_ffmpeg = _local_path(ffmpeg) or ffmpeg
    env = _env_for_layout(lib_dir, local_ffmpeg)
    return detect_tonemap_support(
        local_ffmpeg,
        env,
        use_cache=use_cache,
    )


def is_hdr_capable_tonemap_mode(mode: str) -> bool:
    return mode in (_TONEMAP_MODE_ZSCALE, _TONEMAP_MODE_LIBPLACEBO)


def generator_ffmpeg_is_hdr_capable(custom_path: str = "") -> bool:
    """True when the resolved generator ffmpeg has zscale or libplacebo."""
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, env = resolve_generator_ffmpeg_tools(custom_path)
    if not ffmpeg:
        return False
    mode = detect_tonemap_support(ffmpeg, env)
    return is_hdr_capable_tonemap_mode(mode)


def install_root_is_hdr_capable(install_root: str | None = None) -> bool:
    root = install_root or default_install_root()
    ffmpeg, ffprobe, lib_dir = _layout_from_root(root)
    mode = _tonemap_mode_for_layout(ffmpeg, ffprobe, lib_dir)
    return is_hdr_capable_tonemap_mode(mode)


def generator_ffmpeg_has_libplacebo(custom_path: str = "") -> bool:
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, env = resolve_generator_ffmpeg_tools(custom_path)
    if not ffmpeg:
        return False
    return ffmpeg_has_libplacebo(ffmpeg, env)


def _windows_libplacebo_preferred() -> bool:
    """True on Windows x64 where libplacebo is preferred for DV when Vulkan works."""
    if not sys.platform.startswith("win"):
        return False
    return platform.machine().lower() not in ("aarch64", "arm64")


def _windows_gyan_full_target() -> bool:
    """Back-compat alias; Win x64 prefers a libplacebo-capable build."""
    return _windows_libplacebo_preferred()


def generator_ffmpeg_is_fully_hdr_capable(custom_path: str = "") -> bool:
    """True when generator ffmpeg meets platform HDR requirements (libplacebo on Win x64 + Vulkan)."""
    if not generator_ffmpeg_is_hdr_capable(custom_path):
        return False
    if _windows_libplacebo_preferred() and _generator_vulkan_available(custom_path):
        return generator_ffmpeg_has_libplacebo(custom_path)
    return True


def _generator_vulkan_available(custom_ffmpeg_path: str = "") -> bool:
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, env = resolve_generator_ffmpeg_tools(custom_ffmpeg_path)
    if not ffmpeg:
        return False
    return probe_vulkan_available(ffmpeg, env)


def install_root_is_fully_hdr_capable(install_root: str | None = None) -> bool:
    root = install_root or default_install_root()
    if not install_root_is_hdr_capable(root):
        return False
    if not _windows_libplacebo_preferred():
        return True
    ffmpeg, _, lib_dir = _layout_from_root(root)
    local_ffmpeg = _local_path(ffmpeg) or ffmpeg
    if not local_ffmpeg:
        return False
    env = _env_for_layout(lib_dir, local_ffmpeg)
    if not probe_vulkan_available(local_ffmpeg, env):
        return True
    return ffmpeg_has_libplacebo(local_ffmpeg, env)


def should_offer_ffmpeg_download(custom_ffmpeg_path: str = "") -> bool:
    """True when no ffmpeg/ffprobe can be resolved for generation or playback cropping."""
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, _ = resolve_generator_ffmpeg_tools(custom_ffmpeg_path)
    return ffmpeg is None


def should_offer_hdr_ffmpeg_download(
    hdr_tone_map_enabled: bool,
    custom_ffmpeg_path: str = "",
) -> bool:
    """Offer download only when the resolved generator ffmpeg lacks zscale (and libplacebo on Vulkan hosts)."""
    if not hdr_tone_map_enabled:
        return False
    if should_offer_ffmpeg_download(custom_ffmpeg_path):
        return False
    if generator_ffmpeg_is_fully_hdr_capable(custom_ffmpeg_path):
        return False
    if not (custom_ffmpeg_path or "").strip() and install_root_is_fully_hdr_capable():
        return False
    return True


def _resolved_ffmpeg_under_addon_install(custom_ffmpeg_path: str = "") -> bool:
    """True when the resolved generator ffmpeg lives under the add-on install root."""
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, _ = resolve_generator_ffmpeg_tools(custom_ffmpeg_path)
    if not ffmpeg:
        return False
    local = os.path.normcase(os.path.abspath(_local_path(ffmpeg) or ffmpeg))
    for root in addon_ffmpeg_install_roots():
        root_local = os.path.normcase(os.path.abspath(_local_path(root) or root))
        try:
            if os.path.commonpath([local, root_local]) == root_local:
                return True
        except ValueError:
            continue
    return False


def generator_ffmpeg_vendor(custom_path: str = "") -> str:
    """Vendor label from ``ffmpeg -version`` (jellyfin-ffmpeg / Gyan / BtbN / …)."""
    from ffmpeg_tools import resolve_generator_ffmpeg_tools

    ffmpeg, _, env = resolve_generator_ffmpeg_tools(custom_path)
    if not ffmpeg:
        return "unknown"
    vendor, _ = identify_ffmpeg_build(ffmpeg, env)
    return vendor


def generator_ffmpeg_is_jellyfin(custom_path: str = "") -> bool:
    return generator_ffmpeg_vendor(custom_path) == "jellyfin-ffmpeg"


def should_offer_jellyfin_ffmpeg_upgrade(custom_ffmpeg_path: str = "") -> bool:
    """
    Offer replacing a legacy Gyan/BtbN (or unknown) add-on install with jellyfin-ffmpeg.

    Skips when no ffmpeg is resolved yet (base install handles that), when ffmpeg is
    already jellyfin-ffmpeg, or when a custom path points outside the add-on install.
    """
    if not _ffmpeg_download_url_for_platform():
        return False
    if should_offer_ffmpeg_download(custom_ffmpeg_path):
        return False
    if not _resolved_ffmpeg_under_addon_install(custom_ffmpeg_path):
        return False
    return not generator_ffmpeg_is_jellyfin(custom_ffmpeg_path)


def generator_install_tools_needed(
    *,
    hdr_tone_map_enabled: bool,
    hdr_dovi_tool_fallback_enabled: bool,
    custom_ffmpeg_path: str = "",
) -> bool:
    """True when generator ffmpeg/HDR/dovi auto-install may still be required."""
    if should_offer_ffmpeg_download(custom_ffmpeg_path):
        return True
    if should_offer_jellyfin_ffmpeg_upgrade(custom_ffmpeg_path):
        return True
    if should_offer_hdr_ffmpeg_download(hdr_tone_map_enabled, custom_ffmpeg_path):
        return True
    if should_offer_vulkan_loader_download(hdr_tone_map_enabled, custom_ffmpeg_path):
        return True
    if should_offer_dovi_tool_download(
        hdr_dovi_tool_fallback_enabled,
        hdr_tone_map_enabled=hdr_tone_map_enabled,
        custom_ffmpeg_path=custom_ffmpeg_path,
    ):
        return True
    return False


def install_tools_needed(
    *,
    hdr_tone_map_enabled: bool,
    hdr_dovi_tool_fallback_enabled: bool,
    custom_ffmpeg_path: str = "",
    include_generator_tools: bool = True,
) -> bool:
    """True when preview (Pillow) or generator tool auto-install may still be required."""
    from pillow_installer import should_offer_pillow_download

    if should_offer_pillow_download():
        return True
    if include_generator_tools:
        return generator_install_tools_needed(
            hdr_tone_map_enabled=hdr_tone_map_enabled,
            hdr_dovi_tool_fallback_enabled=hdr_dovi_tool_fallback_enabled,
            custom_ffmpeg_path=custom_ffmpeg_path,
        )
    return False


def dovi_tool_is_installed() -> bool:
    return find_dovi_tool() is not None


def _remove_broken_dovi_tool_at_dest(install_root: str) -> None:
    dest = _dovi_tool_dest_path(install_root)
    if not os.path.isfile(dest):
        return
    local = _local_path(dest) or dest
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
        f"Removing unusable dovi_tool at {dest} (wrong architecture or corrupt)",
        xbmc.LOGWARNING,
    )
    try:
        os.remove(dest)
    except OSError:
        pass


def should_offer_dovi_tool_download(
    hdr_dovi_tool_fallback_enabled: bool,
    hdr_tone_map_enabled: bool = False,
    custom_ffmpeg_path: str = "",
) -> bool:
    if dovi_tool_is_installed():
        return False
    if hdr_dovi_tool_fallback_enabled:
        return True
    if hdr_tone_map_enabled and not _generator_vulkan_available(custom_ffmpeg_path):
        return True
    return False


def _find_dovi_binary(extract_dir: str) -> str | None:
    for dirpath, _, filenames in os.walk(extract_dir):
        for name in filenames:
            if name.lower() in ("dovi_tool", "dovi_tool.exe"):
                return os.path.join(dirpath, name)
    return None


def _dovi_tool_dest_path(install_root: str) -> str:
    name = "dovi_tool.exe" if sys.platform.startswith("win") else "dovi_tool"
    return os.path.join(_local_path(install_root) or install_root, name)


def _verify_dovi_tool(install_root: str) -> tuple[bool, str]:
    path = find_dovi_tool()
    if not path:
        return False, "dovi_tool not found after install"
    local = _local_path(path) or path
    if not _path_is_executable_file(path):
        return False, "dovi_tool is not executable"
    try:
        result = subprocess.run(
            [local, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **subprocess_hide_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return False, detail or "dovi_tool --version failed"
    version = (result.stdout or result.stderr or "").strip().splitlines()[0]
    return True, version or "installed"


def _find_bin_lib_dirs(extract_dir: str) -> tuple[str, str | None] | None:
    for dirpath, dirnames, filenames in os.walk(extract_dir):
        names_lower = {name.lower() for name in filenames}
        if "ffmpeg" in names_lower or "ffmpeg.exe" in names_lower:
            if "ffprobe" in names_lower or "ffprobe.exe" in names_lower:
                bin_dir = dirpath
                root = os.path.dirname(bin_dir)
                for lib_candidate in (
                    os.path.join(root, "lib"),
                    os.path.join(bin_dir, "lib"),
                ):
                    if os.path.isdir(lib_candidate):
                        return bin_dir, lib_candidate
                return bin_dir, None
        if "bin" in {name.lower() for name in dirnames}:
            candidate_bin = os.path.join(dirpath, "bin")
            if not os.path.isfile(os.path.join(candidate_bin, "ffmpeg")) and not os.path.isfile(
                os.path.join(candidate_bin, "ffmpeg.exe")
            ):
                continue
            candidate_lib = os.path.join(dirpath, "lib")
            lib = candidate_lib if os.path.isdir(candidate_lib) else None
            return candidate_bin, lib
    return None


def _copy_tree_contents(src: str, dst: str) -> None:
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        src_path = os.path.join(src, name)
        dst_path = os.path.join(dst, name)
        if os.path.isdir(src_path):
            if os.path.isdir(dst_path):
                _copy_tree_contents(src_path, dst_path)
            else:
                shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
        else:
            shutil.copy2(src_path, dst_path)


def _make_unix_executable(bin_dir: str) -> None:
    for name in ("ffmpeg", "ffprobe"):
        path = os.path.join(bin_dir, name)
        if os.path.isfile(path):
            os.chmod(path, 0o755)


def _remove_install_artifacts(install_root: str) -> None:
    local_root = _local_path(install_root)
    for sub in ("bin", "lib"):
        path = os.path.join(local_root, sub)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)


def _verify_installed(install_root: str) -> tuple[bool, str]:
    ffmpeg, ffprobe, lib_dir = _layout_from_root(install_root)
    local_root = _local_path(install_root) or install_root
    local_ffmpeg = _local_path(ffmpeg) or ffmpeg
    lib_count = _count_shared_libs(lib_dir)
    env = _env_for_layout(lib_dir, local_ffmpeg)
    _log(
        f"Verifying HDR ffmpeg at {local_root}: "
        f"ffmpeg={local_ffmpeg} "
        f"lib={_local_path(lib_dir) if lib_dir else '(none)'} "
        f"shared_libs={lib_count} "
        f"PATH={env.get('PATH', '')[:120] or '(unset)'}"
    )
    mode = _tonemap_mode_for_layout(ffmpeg, ffprobe, lib_dir, use_cache=False)
    if not is_hdr_capable_tonemap_mode(mode) and lib_dir:
        _log("HDR ffmpeg probe with lib/ failed; retrying without shared lib path")
        mode = _tonemap_mode_for_layout(ffmpeg, ffprobe, None, use_cache=False)
    env = _env_for_layout(lib_dir, local_ffmpeg)
    has_lp = ffmpeg_has_libplacebo(local_ffmpeg, env)
    vulkan_ok = probe_vulkan_available(local_ffmpeg, env)
    if not is_hdr_capable_tonemap_mode(mode):
        return False, (
            f"installed ffmpeg lacks zscale/libplacebo filters (detected: {mode}); "
            "install jellyfin-ffmpeg portable (or legacy Gyan/BtbN) via Run / "
            "Install preview tools"
        )
    if vulkan_ok and has_lp:
        _log("HDR ffmpeg verified (zscale + libplacebo, Vulkan available)")
    elif vulkan_ok and _windows_libplacebo_preferred():
        return False, (
            "installed ffmpeg lacks libplacebo filter (required on Windows for "
            "Dolby Vision via Vulkan); re-run Run to install jellyfin-ffmpeg portable"
        )
    elif vulkan_ok:
        _log(
            "HDR ffmpeg verified (zscale; Vulkan available but no libplacebo filter — "
            "Profile 5 Dolby Vision uses dovi_tool + zscale, not libplacebo)"
        )
    else:
        _log(
            "HDR ffmpeg verified for no-Vulkan host (zscale); "
            "Profile 5 Dolby Vision uses dovi_tool, not libplacebo"
        )
    return True, mode


def _download_file(
    url: str,
    dest: str,
    progress: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "service.trickplay/3.0"})
    with urllib.request.urlopen(request, timeout=600) as response:
        total = int(response.headers.get("Content-Length") or 0)
        read = 0
        chunk_size = 1024 * 256
        with open(dest, "wb") as handle:
            while True:
                if should_cancel and should_cancel():
                    raise RuntimeError("download cancelled")
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                handle.write(chunk)
                read += len(chunk)
                if progress:
                    if total > 0:
                        percent = min(int(read * 100 / total), 100)
                        progress(percent, f"Downloading… {read // (1024 * 1024)} MB")
                    else:
                        progress(0, f"Downloading… {read // (1024 * 1024)} MB")


def _extract_archive(archive_path: str, extract_dir: str) -> None:
    if archive_path.lower().endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(extract_dir)
        return
    with tarfile.open(archive_path, "r:*") as tf:
        tf.extractall(extract_dir)


def install_hdr_ffmpeg(
    install_root: str | None = None,
    *,
    progress: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Download HDR ffmpeg into install_root. Returns (ok, detail).

    Tries jellyfin-ffmpeg portable first, then legacy BtbN/Gyan fallbacks.
    """
    root = install_root or default_install_root()
    local_root = _local_path(root)
    candidates = _ffmpeg_download_candidates_for_platform()
    if not candidates:
        return False, f"unsupported platform ({sys.platform} / {platform.machine()})"

    os.makedirs(local_root, exist_ok=True)
    last_error = "no candidates"
    for index, (url, label) in enumerate(candidates):
        if should_cancel and should_cancel():
            return False, "cancelled"
        ok, detail = _install_hdr_ffmpeg_from_url(
            root,
            local_root,
            url,
            label,
            progress=progress,
            should_cancel=should_cancel,
        )
        if ok:
            return True, detail
        last_error = detail
        if index + 1 < len(candidates):
            next_label = candidates[index + 1][1]
            _log(
                f"HDR ffmpeg install via {label} failed ({detail}); "
                f"trying fallback {next_label}",
                xbmc.LOGWARNING,
            )
    return False, last_error


def _install_hdr_ffmpeg_from_url(
    root: str,
    local_root: str,
    url: str,
    label: str,
    *,
    progress: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    temp_dir = tempfile.mkdtemp(prefix="trickplay_ffmpeg_dl_")
    archive_name = os.path.basename(url.split("?")[0])
    archive_path = os.path.join(temp_dir, archive_name)
    extract_dir = os.path.join(temp_dir, "extract")

    try:
        if progress:
            progress(0, f"Downloading HDR ffmpeg ({label})…")
        _log(f"Downloading HDR ffmpeg ({label}) from {url}")
        _download_file(url, archive_path, progress=progress, should_cancel=should_cancel)
        if should_cancel and should_cancel():
            return False, "cancelled"

        os.makedirs(extract_dir, exist_ok=True)
        if progress:
            progress(0, "Extracting…")
        _log(f"Extracting {archive_path}")
        _extract_archive(archive_path, extract_dir)

        found = _find_bin_lib_dirs(extract_dir)
        if not found:
            return False, "could not find ffmpeg/ffprobe in downloaded archive"

        src_bin, src_lib = found
        if progress:
            progress(0, "Installing…")
        _remove_install_artifacts(root)
        dst_bin = os.path.join(local_root, "bin")
        dst_lib = os.path.join(local_root, "lib")
        _copy_tree_contents(src_bin, dst_bin)
        if src_lib:
            _copy_tree_contents(src_lib, dst_lib)
        elif os.path.isdir(dst_lib):
            shutil.rmtree(dst_lib, ignore_errors=True)
        if not sys.platform.startswith("win"):
            _make_unix_executable(dst_bin)

        invalidate_generator_ffmpeg_cache()
        ok, detail = _verify_installed(root)
        if not ok:
            return False, detail
        _persist_generator_ffmpeg_path(root)
        if sys.platform.startswith("win"):
            ffmpeg, _, _ = _layout_from_root(root)
            local_ffmpeg = _local_path(ffmpeg) or ffmpeg
            if local_ffmpeg:
                bin_dir = os.path.dirname(local_ffmpeg)
                if not probe_vulkan_available(
                    local_ffmpeg,
                    _env_for_layout(None, local_ffmpeg),
                ):
                    install_windows_vulkan_loader(bin_dir)
                elif not os.path.isfile(os.path.join(bin_dir, _VULKAN_DLL_NAME)):
                    ok_vk, vk_detail = install_windows_vulkan_loader(bin_dir)
                    if ok_vk:
                        _log(
                            f"Bundled {_VULKAN_DLL_NAME} beside ffmpeg ({vk_detail}) "
                            "for libplacebo / future HDR use"
                        )
                invalidate_generator_ffmpeg_cache()
        _log(f"HDR ffmpeg installed at {local_root} via {label} ({detail})")
        return True, detail
    except (OSError, urllib.error.URLError, tarfile.TarError, zipfile.BadZipFile, RuntimeError) as exc:
        _log(f"HDR ffmpeg install via {label} failed: {exc}", xbmc.LOGWARNING)
        return False, str(exc)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def install_dovi_tool(
    install_root: str | None = None,
    *,
    progress: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Download dovi_tool into generator ffmpeg bin/ (same root as HDR ffmpeg). Returns (ok, detail)."""
    migrate_legacy_dovi_tool_if_needed()
    root = install_root or default_dovi_tool_install_root()
    local_root = _local_path(root) or root
    url = _dovi_tool_download_url_for_platform()
    if not url:
        return False, f"unsupported platform ({sys.platform} / {platform.machine()})"

    os.makedirs(local_root, exist_ok=True)
    temp_dir = tempfile.mkdtemp(prefix="trickplay_dovi_dl_")
    archive_name = os.path.basename(url.split("?")[0])
    archive_path = os.path.join(temp_dir, archive_name)
    extract_dir = os.path.join(temp_dir, "extract")
    dest_path = _dovi_tool_dest_path(root)

    try:
        _remove_broken_dovi_tool_at_dest(root)
        if progress:
            progress(0, "Downloading dovi_tool…")
        _log(f"Downloading dovi_tool from {url}")
        _download_file(url, archive_path, progress=progress, should_cancel=should_cancel)
        if should_cancel and should_cancel():
            return False, "cancelled"

        os.makedirs(extract_dir, exist_ok=True)
        if progress:
            progress(0, "Extracting…")
        _log(f"Extracting {archive_path}")
        _extract_archive(archive_path, extract_dir)

        src_binary = _find_dovi_binary(extract_dir)
        if not src_binary:
            return False, "could not find dovi_tool binary in downloaded archive"

        if progress:
            progress(0, "Installing…")
        if os.path.isfile(dest_path):
            os.remove(dest_path)
        shutil.copy2(src_binary, dest_path)
        if not sys.platform.startswith("win"):
            os.chmod(dest_path, 0o755)

        ok, detail = _verify_dovi_tool(root)
        if not ok:
            return False, detail
        _log(f"dovi_tool installed at {dest_path} ({detail})")
        return True, detail
    except (OSError, urllib.error.URLError, tarfile.TarError, zipfile.BadZipFile, RuntimeError) as exc:
        _log(f"dovi_tool install failed: {exc}", xbmc.LOGWARNING)
        return False, str(exc)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _prompt_and_install_ffmpeg_build(
    *,
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    unsupported_message: str,
    failed_message: str,
    success_message: str,
    declined_log: str,
    cancelled_log: str,
    failed_log: str,
) -> bool:
    """Download and install the platform ffmpeg build. Returns True when the caller may continue."""
    if not _ffmpeg_download_url_for_platform():
        xbmcgui = __import__("xbmcgui")
        xbmcgui.Dialog().ok(title, unsupported_message)
        _log(f"ffmpeg auto-install unsupported on {sys.platform}/{platform.machine()}")
        return True

    xbmcgui = __import__("xbmcgui")
    install_root = default_install_root()
    if not xbmcgui.Dialog().yesno(
        title,
        prompt_yes % install_root,
        nolabel=prompt_no,
        yeslabel=download_yes,
    ):
        _log(declined_log, xbmc.LOGWARNING)
        return True

    monitor = xbmc.Monitor()
    progress = xbmcgui.DialogProgress()
    progress.create(progress_title, "Starting…")
    cancelled = False

    def _should_cancel() -> bool:
        nonlocal cancelled
        if monitor.abortRequested() or progress.iscanceled():
            cancelled = True
            return True
        return False

    def _progress(percent: int, line: str) -> None:
        if _should_cancel():
            return
        progress.update(percent, line)

    try:
        ok, detail = install_hdr_ffmpeg(progress=_progress, should_cancel=_should_cancel)
    finally:
        progress.close()

    if cancelled:
        _log(cancelled_log)
        return True

    if ok:
        _persist_generator_ffmpeg_path(default_install_root())
        xbmcgui.Dialog().notification(title, success_message % detail, xbmcgui.NOTIFICATION_INFO, 5000)
        return True

    xbmcgui.Dialog().ok(title, failed_message % detail)
    _log(f"{failed_log}: {detail}", xbmc.LOGWARNING)
    return True


def prompt_and_install_base_ffmpeg(
    *,
    custom_ffmpeg_path: str = "",
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    unsupported_message: str,
    failed_message: str,
    success_message: str,
) -> bool:
    """Offer ffmpeg download when none is resolved for trickplay generation."""
    if not should_offer_ffmpeg_download(custom_ffmpeg_path):
        return True
    return _prompt_and_install_ffmpeg_build(
        title=title,
        prompt_yes=prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=progress_title,
        unsupported_message=unsupported_message,
        failed_message=failed_message,
        success_message=success_message,
        declined_log="ffmpeg download declined; continuing without bundled ffmpeg",
        cancelled_log="ffmpeg install cancelled by user",
        failed_log="ffmpeg install failed",
    )


def prompt_and_install_hdr_ffmpeg(
    *,
    hdr_tone_map_enabled: bool,
    custom_ffmpeg_path: str = "",
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    unsupported_message: str,
    failed_message: str,
    success_message: str,
) -> bool:
    """
    Offer HDR ffmpeg download when HDR tone mapping is on and zscale/libplacebo is missing.

    Returns True when batch generation may continue, False when the user aborts Run.
    """
    if not should_offer_hdr_ffmpeg_download(hdr_tone_map_enabled, custom_ffmpeg_path):
        if hdr_tone_map_enabled and not generator_ffmpeg_is_hdr_capable(custom_ffmpeg_path):
            _log(
                "HDR tone mapping enabled but generator ffmpeg lacks zscale; "
                "previews may look washed out",
                xbmc.LOGWARNING,
            )
        elif hdr_tone_map_enabled and not _generator_vulkan_available(custom_ffmpeg_path):
            _log(
                "HDR ffmpeg OK without libplacebo (no Vulkan on this device); "
                "HDR10 uses zscale, Profile 5 DV uses dovi_tool",
            )
        elif hdr_tone_map_enabled and _generator_vulkan_available(custom_ffmpeg_path):
            if not generator_ffmpeg_has_libplacebo(custom_ffmpeg_path):
                _log(
                    "HDR ffmpeg OK (zscale); Vulkan available but no libplacebo — "
                    "Profile 5 DV uses dovi_tool + zscale",
                )
        return True

    return _prompt_and_install_ffmpeg_build(
        title=title,
        prompt_yes=prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=progress_title,
        unsupported_message=unsupported_message,
        failed_message=failed_message,
        success_message=success_message,
        declined_log="HDR ffmpeg download declined; continuing with available ffmpeg",
        cancelled_log="HDR ffmpeg install cancelled by user",
        failed_log="HDR ffmpeg install failed",
    )


def prompt_and_install_jellyfin_ffmpeg_upgrade(
    *,
    custom_ffmpeg_path: str = "",
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    unsupported_message: str,
    failed_message: str,
    success_message: str,
) -> bool:
    """Offer replacing a legacy add-on ffmpeg (Gyan/BtbN) with jellyfin-ffmpeg portable."""
    if not should_offer_jellyfin_ffmpeg_upgrade(custom_ffmpeg_path):
        return True
    vendor = generator_ffmpeg_vendor(custom_ffmpeg_path)
    _log(
        f"Offering jellyfin-ffmpeg upgrade (current build: {vendor})",
        xbmc.LOGINFO,
    )
    return _prompt_and_install_ffmpeg_build(
        title=title,
        prompt_yes=prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=progress_title,
        unsupported_message=unsupported_message,
        failed_message=failed_message,
        success_message=success_message,
        declined_log=(
            f"jellyfin-ffmpeg upgrade declined; keeping existing {vendor} build"
        ),
        cancelled_log="jellyfin-ffmpeg upgrade cancelled by user",
        failed_log="jellyfin-ffmpeg upgrade failed",
    )


def prompt_and_install_dovi_tool(
    *,
    hdr_dovi_tool_fallback_enabled: bool,
    hdr_tone_map_enabled: bool = False,
    custom_ffmpeg_path: str = "",
    title: str,
    prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    progress_title: str,
    unsupported_message: str,
    failed_message: str,
    success_message: str,
) -> bool:
    """
    Offer dovi_tool download when HDR dovi_tool fallback is on and missing.

    Returns True when batch generation may continue.
    """
    _remove_broken_dovi_tool_at_dest(default_dovi_tool_install_root())
    migrate_legacy_dovi_tool_if_needed()
    if not should_offer_dovi_tool_download(
        hdr_dovi_tool_fallback_enabled,
        hdr_tone_map_enabled=hdr_tone_map_enabled,
        custom_ffmpeg_path=custom_ffmpeg_path,
    ):
        return True

    if not _dovi_tool_download_url_for_platform():
        xbmcgui = __import__("xbmcgui")
        xbmcgui.Dialog().ok(title, unsupported_message)
        _log(f"dovi_tool auto-install unsupported on {sys.platform}/{platform.machine()}")
        return True

    xbmcgui = __import__("xbmcgui")
    install_root = default_dovi_tool_install_root()
    if not xbmcgui.Dialog().yesno(
        title,
        prompt_yes % install_root,
        nolabel=prompt_no,
        yeslabel=download_yes,
    ):
        _log("dovi_tool download declined; continuing without fallback", xbmc.LOGWARNING)
        return True

    monitor = xbmc.Monitor()
    progress = xbmcgui.DialogProgress()
    progress.create(progress_title, "Starting…")
    cancelled = False

    def _should_cancel() -> bool:
        nonlocal cancelled
        if monitor.abortRequested() or progress.iscanceled():
            cancelled = True
            return True
        return False

    def _progress(percent: int, line: str) -> None:
        if _should_cancel():
            return
        progress.update(percent, line)

    try:
        ok, detail = install_dovi_tool(progress=_progress, should_cancel=_should_cancel)
    finally:
        progress.close()

    if cancelled:
        _log("dovi_tool install cancelled by user")
        return True

    if ok:
        xbmcgui.Dialog().notification(title, success_message % detail, xbmcgui.NOTIFICATION_INFO, 5000)
        return True

    xbmcgui.Dialog().ok(title, failed_message % detail)
    _log(f"dovi_tool install failed: {detail}", xbmc.LOGWARNING)
    return True


def prompt_and_install_generator_tools(
    *,
    hdr_tone_map_enabled: bool,
    hdr_dovi_tool_fallback_enabled: bool,
    custom_ffmpeg_path: str = "",
    title: str,
    base_ffmpeg_prompt_yes: str,
    hdr_ffmpeg_prompt_yes: str,
    dovi_prompt_yes: str,
    prompt_no: str,
    download_yes: str,
    base_ffmpeg_progress_title: str,
    hdr_ffmpeg_progress_title: str,
    dovi_progress_title: str,
    ffmpeg_unsupported_message: str,
    dovi_unsupported_message: str,
    base_ffmpeg_failed_message: str,
    hdr_ffmpeg_failed_message: str,
    dovi_failed_message: str,
    base_ffmpeg_success_message: str,
    hdr_ffmpeg_success_message: str,
    dovi_success_message: str,
    vulkan_prompt_yes: str = "",
    vulkan_success_message: str = "",
    jellyfin_upgrade_prompt_yes: str = "",
    jellyfin_upgrade_success_message: str = "",
) -> bool:
    """Offer ffmpeg, HDR extras, Vulkan loader (Windows), and dovi_tool downloads."""
    prompt_and_install_base_ffmpeg(
        custom_ffmpeg_path=custom_ffmpeg_path,
        title=title,
        prompt_yes=base_ffmpeg_prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=base_ffmpeg_progress_title,
        unsupported_message=ffmpeg_unsupported_message,
        failed_message=base_ffmpeg_failed_message,
        success_message=base_ffmpeg_success_message,
    )
    if is_android():
        # Nothing below can be installed either. Without ffmpeg there is no use going on.
        return not should_offer_ffmpeg_download(custom_ffmpeg_path)
    prompt_and_install_jellyfin_ffmpeg_upgrade(
        custom_ffmpeg_path=custom_ffmpeg_path,
        title=title,
        prompt_yes=jellyfin_upgrade_prompt_yes or (
            "A legacy ffmpeg (Gyan/BtbN) is installed. Replace it with "
            "jellyfin-ffmpeg portable for better HDR / hardware decode support?\n\n"
            "Install location: %s"
        ),
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=hdr_ffmpeg_progress_title,
        unsupported_message=ffmpeg_unsupported_message,
        failed_message=hdr_ffmpeg_failed_message,
        success_message=jellyfin_upgrade_success_message
        or hdr_ffmpeg_success_message,
    )
    vulkan_prompt = vulkan_prompt_yes or (
        "Vulkan (vulkan-1.dll) is missing. Install the Vulkan loader next to ffmpeg?\n\n"
        "Install location: %s"
    )
    vulkan_success = vulkan_success_message or "Vulkan loader installed (%s)"
    prompt_and_install_hdr_ffmpeg(
        hdr_tone_map_enabled=hdr_tone_map_enabled,
        custom_ffmpeg_path=custom_ffmpeg_path,
        title=title,
        prompt_yes=hdr_ffmpeg_prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=hdr_ffmpeg_progress_title,
        unsupported_message=ffmpeg_unsupported_message,
        failed_message=hdr_ffmpeg_failed_message,
        success_message=hdr_ffmpeg_success_message,
    )
    prompt_and_install_vulkan_loader(
        hdr_tone_map_enabled=hdr_tone_map_enabled,
        custom_ffmpeg_path=custom_ffmpeg_path or default_install_root(),
        title=title,
        prompt_yes=vulkan_prompt,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=hdr_ffmpeg_progress_title,
        failed_message=hdr_ffmpeg_failed_message,
        success_message=vulkan_success,
    )
    prompt_and_install_dovi_tool(
        hdr_dovi_tool_fallback_enabled=hdr_dovi_tool_fallback_enabled,
        hdr_tone_map_enabled=hdr_tone_map_enabled,
        custom_ffmpeg_path=custom_ffmpeg_path,
        title=title,
        prompt_yes=dovi_prompt_yes,
        prompt_no=prompt_no,
        download_yes=download_yes,
        progress_title=dovi_progress_title,
        unsupported_message=dovi_unsupported_message,
        failed_message=dovi_failed_message,
        success_message=dovi_success_message,
    )
    return True
