"""Unit tests for v9.6.0 improvements: settings caching, SWIG cleanup, BIF fast-path,
orphan sidecar cleanup, parallel/auto BIF conversion, silent triggers, filmstrip props,
and universal ZIP builder.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_stub_xbmc() -> None:
    """Ensure Kodi stubs exist if this test module is run standalone."""
    if "xbmc" not in sys.modules:
        xbmc_mod = MagicMock()
        xbmc_mod.LOGINFO = 1
        xbmc_mod.LOGWARNING = 2
        xbmc_mod.LOGERROR = 3
        xbmc_mod.getCondVisibility = MagicMock(return_value=False)
        sys.modules["xbmc"] = xbmc_mod
    if "xbmcaddon" not in sys.modules:
        addon_mod = MagicMock()
        sys.modules["xbmcaddon"] = addon_mod
    if "xbmcgui" not in sys.modules:
        gui_mod = MagicMock()
        sys.modules["xbmcgui"] = gui_mod
    if "xbmcvfs" not in sys.modules:
        vfs_mod = MagicMock()
        vfs_mod.translatePath = lambda p: p
        vfs_mod.exists = os.path.exists
        vfs_mod.delete = lambda p: (os.remove(p) or True) if os.path.isfile(p) else False
        sys.modules["xbmcvfs"] = vfs_mod


_make_stub_xbmc()


def _create_sprite_sidecar(video_path: Path, *, width: int = 320, cols: int = 2, rows: int = 2) -> Path:
    stem = video_path.with_suffix("")
    tp_dir = Path(f"{stem}.trickplay") / f"{width} - {cols}x{rows} - 10000"
    tp_dir.mkdir(parents=True, exist_ok=True)
    sprite = Image.new("RGB", (width * cols, 180 * rows), (30, 80, 140))
    # Make cell (0,0) and (1,0) non-black; leave last cell black to exercise trim
    for r in range(rows):
        for c in range(cols):
            color = (40 + c * 50, 60 + r * 50, 120) if not (r == rows - 1 and c == cols - 1) else (0, 0, 0)
            tile = Image.new("RGB", (width, 180), color)
            sprite.paste(tile, (c * width, r * 180))
    sprite.save(tp_dir / "0.jpg", format="JPEG", quality=85)
    return tp_dir


class SettingsChurnAndSwigCleanupTests(unittest.TestCase):
    def test_settings_loaders_construct_single_addon_per_load(self) -> None:
        import generator_settings
        import prefetch_settings
        import preview_settings
        import settings_cache

        self.assertGreaterEqual(settings_cache.CACHE_TTL_SEC, 60.0)

        fake_addon = MagicMock()
        fake_addon.getSettingBool.return_value = False
        fake_addon.getSettingInt.return_value = 100
        fake_addon.getSettingString.return_value = ""

        with patch.object(generator_settings, "_addon", return_value=fake_addon) as mock_gen:
            generator_settings._load_generator_settings()
            self.assertEqual(mock_gen.call_count, 1)

        with patch.object(preview_settings, "_addon", return_value=fake_addon) as mock_prev:
            with patch.object(preview_settings, "_read_skin_overrides", return_value={}):
                preview_settings._load_preview_adjustment_settings()
            self.assertEqual(mock_prev.call_count, 1)

        with patch.object(prefetch_settings, "_addon", return_value=fake_addon) as mock_pref:
            prefetch_settings._load_prefetch_settings()
            self.assertEqual(mock_pref.call_count, 1)

    def test_service_cleanup_and_release_kodi_handles(self) -> None:
        import preview_dialog
        import service

        orig_service_addon = service.ADDON
        orig_service_home = service.HOME_WINDOW
        orig_preview_home = preview_dialog.HOME_WINDOW

        try:
            svc = object.__new__(service.TrickplayService)
            svc.player = MagicMock()
            svc.player.service = svc
            svc.monitor = MagicMock()
            svc.monitor._on_settings_changed = MagicMock()
            svc.monitor._library_batch = MagicMock()
            svc.generator = MagicMock()
            svc.reset_playback_state = MagicMock()

            player_ref = svc.player
            monitor_ref = svc.monitor
            svc.cleanup()

            self.assertIsNone(player_ref.service)
            self.assertIsNone(monitor_ref._on_settings_changed)
            self.assertIsNone(monitor_ref._library_batch)
            self.assertIsNone(svc.player)
            self.assertIsNone(svc.monitor)
            svc.generator.cancel.assert_called_once()

            service.release_kodi_handles()
            self.assertIsNone(service.ADDON)
            self.assertIsNone(service.HOME_WINDOW)
            self.assertIsNone(preview_dialog.HOME_WINDOW)
        finally:
            service.ADDON = orig_service_addon
            service.HOME_WINDOW = orig_service_home
            preview_dialog.HOME_WINDOW = orig_preview_home


class GeneratorBifFastPathTests(unittest.TestCase):
    def test_existing_trickplay_fast_paths_to_bif_without_ffmpeg(self) -> None:
        import bif_format
        import trickplay_generator
        from generator_settings import GeneratorSettings

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Episode.S01E01.mkv"
            video.write_bytes(b"fake-video")
            _create_sprite_sidecar(video, width=320, cols=2, rows=2)

            settings = GeneratorSettings(
                enabled=True,
                tile_width=320,
                grid="2x2",
                interval_ms=10000,
                output_format="both",
                overwrite_existing=False,
            )

            def _os_listdir(path: str):
                entries = os.listdir(path)
                dirs = [e for e in entries if os.path.isdir(os.path.join(path, e))]
                files = [e for e in entries if os.path.isfile(os.path.join(path, e))]
                return dirs, files

            metrics: dict[str, object] = {}
            with patch("xbmcvfs.exists", side_effect=os.path.exists), \
                    patch("xbmcvfs.listdir", side_effect=_os_listdir), \
                    patch.object(
                        trickplay_generator,
                        "resolve_generator_ffmpeg_tools",
                        side_effect=AssertionError("ffmpeg should not be called on fast-path"),
                    ):
                ok = trickplay_generator._generate_trickplay_for_media(
                    str(video), settings, _metrics=metrics
                )

            self.assertTrue(ok)
            bif_file = Path(tmp) / "Episode.S01E01-320.bif"
            self.assertTrue(bif_file.is_file())
            parsed = bif_format.parse_bif_index(str(bif_file))
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed.frame_count, 3)


class OrphanCleanupTests(unittest.TestCase):
    def test_scan_and_delete_only_orphaned_bifs_and_trickplay_dirs(self) -> None:
        import orphan_cleanup

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season = root / "Show" / "Season 1"
            season.mkdir(parents=True)

            # Active episode with matching sidecars (must be KEPT)
            active_vid = season / "Show.S01E01.2160p.mkv"
            active_vid.write_bytes(b"video")
            active_bif = season / "Show.S01E01.2160p-320.bif"
            active_bif.write_bytes(b"bif")
            active_plain_bif = season / "Show.S01E01.2160p.bif"
            active_plain_bif.write_bytes(b"bif")
            active_tp = season / "Show.S01E01.2160p.trickplay" / "320 - 10x10"
            active_tp.mkdir(parents=True)
            (active_tp / "0.jpg").write_bytes(b"jpg")
            # Inner .bif inside active .trickplay must NOT be flagged
            (active_tp.parent / "320.bif").write_bytes(b"inner")

            # Stale sidecars from an old 1080p filename (must be DELETED)
            stale_bif = season / "Show.S01E01.1080p-320.bif"
            stale_bif.write_bytes(b"old-bif")
            stale_tp = season / "Show.S01E01.1080p.trickplay"
            (stale_tp / "320 - 10x10").mkdir(parents=True)
            (stale_tp / "320 - 10x10" / "0.jpg").write_bytes(b"old-jpg")

            def _os_listdir(path: str):
                entries = os.listdir(path)
                dirs = [e for e in entries if os.path.isdir(os.path.join(path, e))]
                files = [e for e in entries if os.path.isfile(os.path.join(path, e))]
                return dirs, files

            with patch("xbmcvfs.listdir", side_effect=_os_listdir):
                scan = orphan_cleanup.scan_orphaned_sidecars(str(root))
                self.assertEqual(len(scan.orphan_bifs), 1)
                self.assertTrue(scan.orphan_bifs[0].endswith("Show.S01E01.1080p-320.bif"))
                self.assertEqual(len(scan.orphan_trickplay_dirs), 1)
                self.assertTrue(
                    scan.orphan_trickplay_dirs[0].endswith("Show.S01E01.1080p.trickplay")
                )

                del_bifs, del_dirs, failed = orphan_cleanup.delete_orphaned_sidecars(scan)
                self.assertEqual((del_bifs, del_dirs, failed), (1, 1, 0))

            self.assertFalse(stale_bif.exists())
            self.assertFalse(stale_tp.exists())
            self.assertTrue(active_vid.exists())
            self.assertTrue(active_bif.exists())
            self.assertTrue(active_plain_bif.exists())
            self.assertTrue((active_tp / "0.jpg").exists())
            self.assertTrue((active_tp.parent / "320.bif").exists())


class ParallelAndAutoBifConversionTests(unittest.TestCase):
    def test_parallel_batch_bif_conversion_creates_valid_bifs(self) -> None:
        import bif_format
        from trickplay_resolver import TrickplayResolution

        with tempfile.TemporaryDirectory() as tmp:
            candidates = []
            for idx in range(3):
                vid = Path(tmp) / f"Ep0{idx + 1}.mkv"
                vid.write_bytes(b"v")
                tp_dir = _create_sprite_sidecar(vid, width=320, cols=2, rows=2)
                res = TrickplayResolution(
                    width=320,
                    tile_width=2,
                    tile_height=2,
                    tiles_dir=str(tp_dir),
                    tile_paths=(str(tp_dir / "0.jpg"),),
                    interval_ms=10000,
                    thumb_width=320,
                    thumb_height=180,
                    thumbnail_count=4,
                )
                out_bif = str(Path(tmp) / f"Ep0{idx + 1}-320.bif")
                candidates.append((str(vid), res, out_bif))

            converted, failed, cancelled = bif_format.convert_batch_trickplay_to_bif(
                candidates, max_workers=2
            )
            self.assertEqual((converted, failed, cancelled), (3, 0, False))
            for _m, _r, out_bif in candidates:
                self.assertTrue(os.path.isfile(out_bif))
                idx_info = bif_format.parse_bif_index(out_bif)
                self.assertIsNotNone(idx_info)
                assert idx_info is not None
                self.assertEqual(idx_info.frame_count, 3)

    def test_library_update_auto_convert_bif_works_when_generator_disabled(self) -> None:
        import library_update_batch
        from generator_settings import GeneratorSettings

        worker = MagicMock()
        worker.enqueue_bif_conversions.return_value = 1
        batch = library_update_batch.LibraryUpdateBatch(worker)

        settings = GeneratorSettings(
            enabled=False,
            on_library_update=False,
            auto_convert_bif=True,
            library_path="",
        )
        with patch.object(
                    library_update_batch, "read_generator_settings", return_value=settings
                ), \
                patch.object(
                    library_update_batch,
                    "_resolve_video_path",
                    return_value="/media/TV/Ep1.mkv",
                ), \
                patch.object(
                    library_update_batch.xbmc, "Player", return_value=MagicMock(isPlayingVideo=MagicMock(return_value=False))
                ):
            batch.on_notification(
                "xbmc",
                "VideoLibrary.OnAdd",
                '{"type": "episode", "id": 42}',
            )
            worker.enqueue_paths.assert_not_called()
            worker.enqueue_bif_conversions.assert_called_once_with(["/media/TV/Ep1.mkv"])


class SilentTriggersAndFilmstripTests(unittest.TestCase):
    def test_script_generator_parses_silent_and_path_args(self) -> None:
        import script_generator

        argv = ["script_generator.py", "cleanup_orphans", "silent", "path=/media/TV"]
        self.assertEqual(script_generator._resolve_mode(argv), "cleanup_orphans")
        self.assertTrue(script_generator._is_silent_mode(argv))
        self.assertEqual(script_generator._extract_path_arg(argv), "/media/TV")

        argv2 = ["script_generator.py", "convert_bif", "headless"]
        self.assertEqual(script_generator._resolve_mode(argv2), "convert_bif")
        self.assertTrue(script_generator._is_silent_mode(argv2))
        self.assertEqual(script_generator._extract_path_arg(argv2), "")

    def test_silent_cleanup_orphans_runs_without_dialogs(self) -> None:
        import generator_settings
        import script_tools

        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "OldMovie-320.bif"
            stale.write_bytes(b"stale")

            def _os_listdir(path: str):
                entries = os.listdir(path)
                dirs = [e for e in entries if os.path.isdir(os.path.join(path, e))]
                files = [e for e in entries if os.path.isfile(os.path.join(path, e))]
                return dirs, files

            with patch.object(
                        generator_settings,
                        "read_generator_settings",
                        return_value=generator_settings.GeneratorSettings(),
                    ), \
                    patch("xbmcvfs.exists", side_effect=os.path.exists), \
                    patch("xbmcvfs.listdir", side_effect=_os_listdir), \
                    patch.object(script_tools.xbmcgui, "Dialog") as mock_dlg, \
                    patch.object(script_tools.xbmcgui, "DialogProgress") as mock_prog:
                script_tools.run_cleanup_orphans_dialog(silent=True, target_path=tmp)
                mock_dlg.assert_not_called()
                mock_prog.assert_not_called()
            self.assertFalse(stale.exists())

    def test_preview_controller_publishes_prev_and_next_neighbor_thumbs(self) -> None:
        import preview_dialog
        from trickplay_resolver import TrickplayLookup, TrickplayResolution

        ctrl = preview_dialog.PreviewDialogController("/addon")
        res = TrickplayResolution(
            width=320,
            tile_width=10,
            tile_height=10,
            tiles_dir="/media",
            tile_paths=("/media/0.jpg",),
            interval_ms=10000,
            thumb_width=320,
            thumb_height=180,
            thumbnail_count=5,
            bif_path="/media/movie-320.bif",
        )
        ctrl._last_resolution = res
        lookup = TrickplayLookup(
            tile_path="/media/movie-320.bif",
            col=2,
            row=0,
            thumb_width=320,
            thumb_height=180,
            thumb_index=2,
            target_second=20,
        )

        published: dict[str, str | None] = {}

        def _fake_ready(tile_path: str, col: int, row: int, w: int, h: int):
            return f"/tmp/live/frame_{col}.jpg"

        with patch.object(preview_dialog, "get_ready_thumb_path", side_effect=_fake_ready), \
                patch.object(preview_dialog, "_thumb_texture_path", side_effect=lambda p: p), \
                patch.object(preview_dialog, "_set_properties", side_effect=lambda d: published.update(d)), \
                patch.object(preview_dialog, "_dialog_seekbar_visible", return_value=False):
            ctrl._publish_preview_state(lookup, 50, "/tmp/live/frame_2.jpg")

        self.assertEqual(published[preview_dialog.PROP_PREVIEW_IMAGE], "/tmp/live/frame_2.jpg")
        self.assertEqual(published[preview_dialog.PROP_PREVIEW_PREV_IMAGE], "/tmp/live/frame_1.jpg")
        self.assertEqual(published[preview_dialog.PROP_PREVIEW_NEXT_IMAGE], "/tmp/live/frame_3.jpg")


class BuildZipScriptTests(unittest.TestCase):
    def test_build_zip_creates_clean_cross_platform_archive(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import build_zip

        with tempfile.TemporaryDirectory() as tmp:
            addon_id, version = build_zip.read_addon_metadata(REPO_ROOT)
            out = build_zip.build_addon_zip(REPO_ROOT, out_dir=Path(tmp))
            self.assertTrue(out.is_file())
            self.assertEqual(out.name, f"{addon_id}-{version}.zip")
            with zipfile.ZipFile(out, "r") as zf:
                self.assertIsNone(zf.testzip())
                names = zf.namelist()
                self.assertIn("service.trickplay/addon.xml", names)
                self.assertIn("service.trickplay/orphan_cleanup.py", names)
                self.assertFalse(any("\\" in n for n in names))
                self.assertFalse(any(n.startswith("service.trickplay/tests/") for n in names))
                self.assertFalse(any(n.startswith("service.trickplay/scripts/") for n in names))


if __name__ == "__main__":
    unittest.main()
