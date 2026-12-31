"""Tests for v9.5 performance, overlay delta/chapter, auto-reapply, and settings UX."""

from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent


class OverlayDeltaChapterTests(unittest.TestCase):
    def test_format_seek_delta_positive_negative_and_zero(self) -> None:
        from preview_dialog import format_seek_delta

        self.assertEqual(format_seek_delta(150, 60), "+1:30")
        self.assertEqual(format_seek_delta(15, 60), "-0:45")
        self.assertEqual(format_seek_delta(60, 60), "")
        self.assertEqual(format_seek_delta(60, None), "")

    def test_format_preview_label_combines_delta_and_chapter(self) -> None:
        from preview_dialog import format_preview_label

        self.assertEqual(
            format_preview_label(
                750,
                play_seconds=660,
                show_delta=True,
                chapter_name="Opening Credits",
                show_chapter=True,
            ),
            "12:30 (+1:30) · Opening Credits",
        )
        self.assertEqual(
            format_preview_label(
                750,
                play_seconds=660,
                show_delta=False,
                chapter_name="Opening Credits",
                show_chapter=False,
            ),
            "12:30",
        )

    def test_format_preview_label_truncates_long_chapter(self) -> None:
        from preview_dialog import format_preview_label

        long_name = "A Very Long Chapter Title That Would Overflow The Preview Label"
        result = format_preview_label(
            120,
            play_seconds=120,
            show_delta=True,
            chapter_name=long_name,
            show_chapter=True,
        )
        self.assertTrue(result.startswith("2:00 · "))
        self.assertTrue(result.endswith("…"))
        self.assertLessEqual(len(result.split(" · ", 1)[1]), 28)

    def test_batched_set_properties_resolves_seekbar_window_once(self) -> None:
        import preview_dialog

        fake_home = MagicMock()
        fake_seekbar = MagicMock()
        with patch.object(preview_dialog, "HOME_WINDOW", fake_home), \
                patch.object(
                    preview_dialog,
                    "_seekbar_window_unconditional",
                    return_value=fake_seekbar,
                ) as mock_win:
            preview_dialog._set_properties(
                {
                    "Trickplay.PreviewTime": "1:00 (+0:30)",
                    "Trickplay.PreviewDelta": "+0:30",
                    "Trickplay.PreviewChapter": None,
                }
            )
            mock_win.assert_called_once()
            self.assertEqual(fake_home.setProperty.call_count, 2)
            self.assertEqual(fake_home.clearProperty.call_count, 1)
            self.assertEqual(fake_seekbar.setProperty.call_count, 2)
            self.assertEqual(fake_seekbar.clearProperty.call_count, 1)


class AdaptivePlaybackPollingTests(unittest.TestCase):
    def _make_service(self):
        import service

        svc = object.__new__(service.TrickplayService)
        svc.player = MagicMock()
        svc.player.isPlayingVideo.return_value = True
        svc.poll_ms = 100
        svc._last_poll_seek_ui = False
        svc._last_poll_scrubbing = False
        svc.preview_active = False
        svc.preview_visible = False
        svc.was_seeking = False
        svc._pending_seek_ui_warm = False
        return service, svc

    def test_passive_playback_backs_off_to_playback_idle_poll(self) -> None:
        service, svc = self._make_service()
        self.assertEqual(svc._adaptive_poll_ms(), service.POLL_MS_PLAYBACK_IDLE)

    def test_seek_ui_or_scrubbing_uses_fast_poll_ms(self) -> None:
        _service, svc = self._make_service()
        svc._last_poll_seek_ui = True
        self.assertEqual(svc._adaptive_poll_ms(), 100)

        svc._last_poll_seek_ui = False
        svc._last_poll_scrubbing = True
        self.assertEqual(svc._adaptive_poll_ms(), 100)


class AutoReapplySnippetTests(unittest.TestCase):
    def test_auto_reapply_does_nothing_when_disabled(self) -> None:
        import snippet_nudge

        health = SimpleNamespace(
            skin_id="skin.estuary.modv2",
            snippet_state="stale",
            overlay_revision=5,
        )
        with patch.object(
            snippet_nudge, "auto_reapply_skin_snippet_enabled", return_value=False
        ):
            self.assertFalse(snippet_nudge.maybe_auto_reapply_snippet(health))

    def test_auto_reapply_installs_and_reloads_when_enabled(self) -> None:
        import snippet_nudge
        import skin_snippet_installer

        health = SimpleNamespace(
            skin_id="skin.estuary.modv2",
            snippet_state="stale",
            overlay_revision=5,
        )
        fake_addon = MagicMock()
        fake_addon.getAddonInfo.return_value = "/addon"
        with patch.object(
                    snippet_nudge, "auto_reapply_skin_snippet_enabled", return_value=True
                ), \
                patch.object(snippet_nudge, "_addon", return_value=fake_addon), \
                patch.object(
                    skin_snippet_installer, "build_install_plan", return_value=["plan"]
                ), \
                patch.object(
                    skin_snippet_installer,
                    "plan_has_installable_targets",
                    return_value=True,
                ), \
                patch.object(
                    skin_snippet_installer, "execute_install_plan", return_value=["ok"]
                ), \
                patch.object(
                    skin_snippet_installer,
                    "summarize_outcomes",
                    return_value=(1, 0, 0, 1),
                ), \
                patch.object(
                    skin_snippet_installer, "schedule_skin_reload"
                ) as mock_reload:
            self.assertTrue(snippet_nudge.maybe_auto_reapply_snippet(health))
            mock_reload.assert_called_once()


class SettingsUXTests(unittest.TestCase):
    def test_tools_skin_category_and_new_settings_exist(self) -> None:
        tree = ET.parse(ROOT / "resources" / "settings.xml")
        root = tree.getroot()
        categories = {cat.attrib.get("id") for cat in root.findall(".//category")}
        self.assertIn("tools_skin", categories)
        setting_ids = {s.attrib.get("id") for s in root.findall(".//setting")}
        for expected in (
            "auto_reapply_skin_snippet",
            "show_seek_delta",
            "show_chapter_name",
            "install_skin_snippet_current",
            "preview_display_mode",
            "prefer_bif",
            "convert_to_bif",
            "generator_output_format",
        ):
            self.assertIn(expected, setting_ids)

        for po_rel in (
            Path("resources") / "language" / "English" / "strings.po",
            Path("resources") / "language" / "resource.language.en_gb" / "strings.po",
        ):
            po_text = (ROOT / po_rel).read_text(encoding="utf-8")
            for sid in range(32269, 32302):
                self.assertIn(f'msgctxt "#{sid}"', po_text)
            for label_id in {
                elem.attrib.get("label")
                for elem in root.findall(".//*[@label]")
                if (elem.attrib.get("label") or "").isdigit()
            }:
                self.assertIn(f'msgctxt "#{label_id}"', po_text)


class BuiltInOverlayTests(unittest.TestCase):
    def test_trickplay_preview_xml_is_valid_and_has_expected_controls(self) -> None:
        xml_path = (
            ROOT / "resources" / "skins" / "Default" / "1080i" / "TrickplayPreview.xml"
        )
        tree = ET.parse(xml_path)
        root = tree.getroot()
        control_ids = {c.attrib.get("id") for c in root.findall(".//control")}
        self.assertTrue({"399", "401", "402"}.issubset(control_ids))

    def test_display_mode_selection_auto_skin_overlay(self) -> None:
        import preview_overlay

        with patch.object(preview_overlay, "preview_display_mode", return_value="overlay"):
            self.assertTrue(preview_overlay.should_use_builtin_overlay())
            self.assertFalse(preview_overlay.can_fallback_to_skin_snippet())

        with patch.object(preview_overlay, "preview_display_mode", return_value="skin"):
            self.assertFalse(preview_overlay.should_use_builtin_overlay())
            self.assertFalse(preview_overlay.can_fallback_to_skin_snippet())

        with patch.object(preview_overlay, "preview_display_mode", return_value="auto"), \
                patch.object(preview_overlay, "_active_skin_has_snippet", return_value=True):
            self.assertFalse(preview_overlay.should_use_builtin_overlay())
            self.assertTrue(preview_overlay.can_fallback_to_skin_snippet())

        with patch.object(preview_overlay, "preview_display_mode", return_value="auto"), \
                patch.object(preview_overlay, "_active_skin_has_snippet", return_value=False):
            self.assertTrue(preview_overlay.should_use_builtin_overlay())
            self.assertFalse(preview_overlay.can_fallback_to_skin_snippet())

    def test_snippet_nudge_suppressed_in_forced_overlay_mode(self) -> None:
        import preview_overlay
        import snippet_nudge

        health = SimpleNamespace(
            skin_id="skin.estuary.modv2",
            snippet_state="missing",
            overlay_revision=0,
        )
        with patch.object(preview_overlay, "preview_display_mode", return_value="overlay"):
            self.assertFalse(snippet_nudge.snippet_needs_attention(health))

    def test_overlay_attaches_to_video_fullscreen_and_removes_on_hide(self) -> None:
        import preview_overlay

        state = preview_overlay.OverlayRenderState(
            left=192,
            top=756,
            width=320,
            height=180,
            label_height=36,
            image_path="/tmp/thumb.jpg",
            time_label="12:30 (+1:00)",
            show_timestamp=True,
            color_diffuse="FFFFFFFF",
        )
        fake_window = MagicMock()
        fake_window.getWidth.return_value = 1280
        fake_window.getHeight.return_value = 720
        fake_border = MagicMock()
        fake_image = MagicMock()
        fake_label = MagicMock()

        overlay = preview_overlay.BuiltInPreviewOverlay("/addon")
        with patch.object(preview_overlay, "blocking_dialog_visible", return_value=False), \
                patch.object(
                    preview_overlay, "_fullscreen_video_window", return_value=fake_window
                ), \
                patch.object(
                    preview_overlay.xbmcgui,
                    "ControlImage",
                    side_effect=[fake_border, fake_image],
                ) as mock_img_cls, \
                patch.object(
                    preview_overlay.xbmcgui, "ControlLabel", return_value=fake_label
                ) as mock_lbl_cls:
            self.assertTrue(overlay.show_or_update(state))
            self.assertTrue(overlay.is_visible)
            fake_window.addControls.assert_called_once_with(
                [fake_border, fake_image, fake_label]
            )
            # 1920x1080 -> 1280x720 scaling (2/3), plus 1px border around thumb
            border_args = mock_img_cls.call_args_list[0][0]
            img_args = mock_img_cls.call_args_list[1][0]
            self.assertEqual(border_args[:4], (127, 503, 215, 122))
            self.assertEqual(img_args[:4], (128, 504, 213, 120))
            mock_lbl_cls.assert_called_once()

            # Updating to a new image updates existing controls in place.
            state2 = preview_overlay.OverlayRenderState(
                left=384,
                top=756,
                width=320,
                height=180,
                label_height=36,
                image_path="/tmp/thumb2.jpg",
                time_label="13:00 (+1:30)",
                show_timestamp=True,
                color_diffuse="FFFFFFFF",
            )
            self.assertTrue(overlay.show_or_update(state2))
            fake_image.setImage.assert_called_once_with("/tmp/thumb2.jpg")
            fake_label.setLabel.assert_called_once_with("13:00 (+1:30)")

        with patch.object(preview_overlay, "blocking_dialog_visible", return_value=True):
            self.assertFalse(overlay.show_or_update(state))
            self.assertFalse(overlay.is_visible)
            fake_window.removeControls.assert_called_once_with(
                [fake_border, fake_image, fake_label]
            )

    def test_live_preview_paths_are_monotonic_and_pruned(self) -> None:
        import os
        import tempfile
        import thumb_cropper

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(thumb_cropper, "TEMP_DIR", tmp), \
                    patch.object(thumb_cropper, "_live_ring", thumb_cropper.deque()):
                paths = []
                for _ in range(thumb_cropper._LIVE_SLOT_COUNT + 4):
                    p = thumb_cropper._next_live_preview_path()
                    Path(p).write_bytes(b"jpg")
                    paths.append(p)
                self.assertEqual(len(set(paths)), len(paths))
                remaining = os.listdir(os.path.join(tmp, "live"))
                self.assertEqual(len(remaining), thumb_cropper._LIVE_SLOT_COUNT)


class AeonFuseProfileTests(unittest.TestCase):
    def test_aeon_fuse_skin_id_detected(self) -> None:
        from skin_profiles import AEON_FUSE, is_known_skin, profile_for_skin_id

        self.assertTrue(is_known_skin("skin.aeon.fuse"))
        self.assertEqual(profile_for_skin_id("skin.aeon.fuse"), AEON_FUSE)
        self.assertEqual(profile_for_skin_id("unknown", override="aeon_fuse"), AEON_FUSE)

    def test_aeon_fuse_small_osd_and_big_osd_geometry(self) -> None:
        import xbmc
        from skin_profiles import AEON_FUSE, SkinProfile

        # Small OSD with VGlass compact bar
        with patch.object(SkinProfile, "full_osd_visible", return_value=False), \
                patch.object(
                    xbmc,
                    "getCondVisibility",
                    side_effect=lambda expr: expr == "Skin.HasSetting(aeon.vglass)",
                ):
            self.assertEqual(AEON_FUSE.active_seekbar(), (292, 816, 1330))

        # Big OSD (Aeon / VGlass)
        with patch.object(SkinProfile, "full_osd_visible", return_value=True), \
                patch.object(xbmc, "getCondVisibility", return_value=False):
            self.assertEqual(AEON_FUSE.active_seekbar(), (560, 740, 1300))

        # Big OSD (Fused Glass)
        with patch.object(SkinProfile, "full_osd_visible", return_value=True), \
                patch.object(
                    xbmc,
                    "getCondVisibility",
                    side_effect=lambda expr: expr == "Skin.HasSetting(aeon.fglass)",
                ):
            self.assertEqual(AEON_FUSE.active_seekbar(), (388, 726, 1404))

    def test_all_new_installed_skin_profiles_detected(self) -> None:
        from skin_profiles import (
            BALD,
            DAYLIGHT,
            DUOTONE,
            ESTUARY,
            ESTUARY_MODV2,
            FOLD,
            GLASS,
            GROOVE,
            MAJAN,
            PASSEPARTOUT,
            SIXDEGREES,
            is_known_skin,
            profile_for_skin_id,
        )

        cases = (
            ("skin.estuary", ESTUARY),
            ("skin.estuary.modv2", ESTUARY_MODV2),
            ("skin.bald", BALD),
            ("skin.daylight", DAYLIGHT),
            ("skin.duotone", DUOTONE),
            ("skin.fold", FOLD),
            ("skin.glass", GLASS),
            ("skin.groove", GROOVE),
            ("skin.majan", MAJAN),
            ("skin.passepartout", PASSEPARTOUT),
            ("skin.sixdegrees", SIXDEGREES),
        )
        for skin_id, expected in cases:
            with self.subTest(skin_id=skin_id):
                self.assertTrue(is_known_skin(skin_id))
                self.assertIs(profile_for_skin_id(skin_id), expected)

    def test_refresh_placement_repositions_on_small_to_big_osd_switch(self) -> None:
        import osd_layout
        import preview_dialog
        from skin_profiles import AEON_FUSE, SkinProfile
        from trickplay_resolver import TrickplayLookup

        controller = preview_dialog.PreviewDialogController("/addon")
        lookup = TrickplayLookup(
            tile_path="/tmp/0.jpg",
            col=0,
            row=0,
            thumb_width=320,
            thumb_height=180,
            thumb_index=0,
            target_second=300,
        )
        with patch.object(osd_layout, "active_profile", return_value=AEON_FUSE), \
                patch("skin_profiles.active_profile", return_value=AEON_FUSE), \
                patch.object(SkinProfile, "active_seekbar", return_value=(292, 816, 1330)), \
                patch.object(preview_dialog, "_set_properties"), \
                patch.object(controller, "_sync_overlay") as mock_sync:
            controller._publish_preview_state(lookup, 600, "/tmp/thumb.jpg")
            small_top = controller._last_placement.top

            # Still small OSD -> no refresh needed
            self.assertFalse(controller.refresh_placement_if_needed())

        with patch.object(osd_layout, "active_profile", return_value=AEON_FUSE), \
                patch("skin_profiles.active_profile", return_value=AEON_FUSE), \
                patch.object(SkinProfile, "active_seekbar", return_value=(560, 740, 1300)), \
                patch.object(preview_dialog, "_set_properties"), \
                patch.object(controller, "_sync_overlay") as mock_sync:
            # Switched to big OSD -> repositions immediately
            self.assertTrue(controller.refresh_placement_if_needed())
            big_top = controller._last_placement.top
            self.assertLess(big_top, small_top)
            mock_sync.assert_called_once()


class SkippyChapterFallbackTests(unittest.TestCase):
    def test_uses_skippy_window_snapshot_when_kodi_chapter_empty(self) -> None:
        import json
        import skippy_chapters

        payload = json.dumps(
            {
                "v": 1,
                "path": "/media/ep1.mkv",
                "segments": [
                    {"start": 10.0, "end": 85.0, "label": "Intro"},
                    {"start": 1200.0, "end": 1290.0, "label": "Credits"},
                ],
            }
        )
        fake_win = MagicMock()
        fake_win.getProperty.return_value = payload
        with patch.object(skippy_chapters.xbmc, "getInfoLabel", return_value=""), \
                patch.object(skippy_chapters.xbmcgui, "Window", return_value=fake_win):
            self.assertEqual(
                skippy_chapters.resolve_chapter_or_skippy_label(45, "/media/ep1.mkv"),
                "Intro",
            )
            self.assertEqual(
                skippy_chapters.resolve_chapter_or_skippy_label(500, "/media/ep1.mkv"),
                "",
            )
            self.assertEqual(
                skippy_chapters.resolve_chapter_or_skippy_label(1250, "/media/ep1.mkv"),
                "Credits",
            )

    def test_falls_back_to_chapters_xml_and_edl_sidecars(self) -> None:
        import tempfile
        import skippy_chapters

        skippy_chapters.invalidate_skippy_chapter_cache()
        fake_win = MagicMock()
        fake_win.getProperty.return_value = ""
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Show.S01E01.mkv"
            video.write_bytes(b"")
            chapters_xml = Path(tmp) / "Show.S01E01_chapters.xml"
            chapters_xml.write_text(
                "<Chapters><EditionEntry>"
                "<ChapterAtom><ChapterTimeStart>00:00:00.000</ChapterTimeStart>"
                "<ChapterDisplay><ChapterString>Cold Open</ChapterString></ChapterDisplay></ChapterAtom>"
                "<ChapterAtom><ChapterTimeStart>00:02:00.000</ChapterTimeStart>"
                "<ChapterDisplay><ChapterString>Main Story</ChapterString></ChapterDisplay></ChapterAtom>"
                "</EditionEntry></Chapters>",
                encoding="utf-8",
            )
            with patch.object(skippy_chapters.xbmc, "getInfoLabel", return_value=""), \
                    patch.object(skippy_chapters.xbmcgui, "Window", return_value=fake_win):
                self.assertEqual(
                    skippy_chapters.resolve_chapter_or_skippy_label(30, str(video)),
                    "Cold Open",
                )
                self.assertEqual(
                    skippy_chapters.resolve_chapter_or_skippy_label(180, str(video)),
                    "Main Story",
                )

            chapters_xml.unlink()
            skippy_chapters.invalidate_skippy_chapter_cache()
            edl = Path(tmp) / "Show.S01E01.edl"
            edl.write_text("15.0 95.0 4 # Opening Theme\n", encoding="utf-8")
            with patch.object(skippy_chapters.xbmc, "getInfoLabel", return_value=""), \
                    patch.object(skippy_chapters.xbmcgui, "Window", return_value=fake_win):
                self.assertEqual(
                    skippy_chapters.resolve_chapter_or_skippy_label(50, str(video)),
                    "Opening Theme",
                )


class BifFormatTests(unittest.TestCase):
    def test_write_parse_read_and_resolve_bif(self) -> None:
        import io
        import tempfile
        import bif_format
        import thumb_cropper
        import trickplay_resolver
        from PIL import Image

        frames: list[bytes] = []
        for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
            buf = io.BytesIO()
            Image.new("RGB", (320, 180), color).save(buf, format="JPEG")
            frames.append(buf.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Movie.mkv"
            video.write_bytes(b"")
            bif_path = Path(tmp) / "Movie-320.bif"
            self.assertTrue(bif_format.write_bif_file(str(bif_path), frames, 10000))

            index = bif_format.parse_bif_index(str(bif_path))
            self.assertIsNotNone(index)
            assert index is not None
            self.assertEqual(index.frame_count, 3)
            self.assertEqual(index.interval_ms, 10000)
            self.assertEqual((index.thumb_width, index.thumb_height), (320, 180))
            self.assertEqual(bif_format.read_bif_frame_bytes(str(bif_path), 1), frames[1])

            with patch.object(trickplay_resolver, "_prefer_bif_enabled", return_value=True):
                res = trickplay_resolver.load_trickplay_for_file(str(video), 320, 10000, 30)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.bif_path, str(bif_path))
            self.assertTrue(res.is_usable)

            lookup = trickplay_resolver.lookup_thumbnail(res, 20, 10000)
            self.assertIsNotNone(lookup)
            assert lookup is not None
            self.assertEqual(lookup.col, 2)

            cache_dir = Path(tmp) / "cache"
            temp_dir = Path(tmp) / "temp"
            with patch.object(thumb_cropper, "CACHE_DIR", str(cache_dir)), \
                    patch.object(thumb_cropper, "TEMP_DIR", str(temp_dir)):
                thumb_path = thumb_cropper.get_cropped_thumb_path(
                    lookup.tile_path,
                    lookup.col,
                    lookup.row,
                    lookup.thumb_width,
                    lookup.thumb_height,
                )
            self.assertIsNotNone(thumb_path)
            assert thumb_path is not None
            self.assertTrue(Path(thumb_path).is_file())
            self.assertEqual(Path(thumb_path).read_bytes(), frames[2])

    def test_convert_trickplay_to_bif_keeps_trickplay_and_trims_black_tail(self) -> None:
        import tempfile
        import bif_format
        from PIL import Image
        from trickplay_resolver import TrickplayResolution

        with tempfile.TemporaryDirectory() as tmp:
            tp_dir = Path(tmp) / "Show.S01E01.trickplay" / "320 - 2x2 - 5000"
            tp_dir.mkdir(parents=True)
            tile_path = tp_dir / "0.jpg"
            # 2x2 grid of 160x90: 3 colored cells + 1 black padding cell
            sprite = Image.new("RGB", (320, 180), (0, 0, 0))
            sprite.paste(Image.new("RGB", (160, 90), (200, 40, 40)), (0, 0))
            sprite.paste(Image.new("RGB", (160, 90), (40, 200, 40)), (160, 0))
            sprite.paste(Image.new("RGB", (160, 90), (40, 40, 200)), (0, 90))
            sprite.save(tile_path, format="JPEG", quality=90)

            res = TrickplayResolution(
                width=160,
                tile_width=2,
                tile_height=2,
                tiles_dir=str(tp_dir),
                tile_paths=(str(tile_path),),
                interval_ms=5000,
                thumb_width=160,
                thumb_height=90,
                thumbnail_count=4,
            )
            out_bif = Path(tmp) / "Show.S01E01-160.bif"
            ok, count = bif_format.convert_trickplay_to_bif(res, str(out_bif))
            self.assertTrue(ok)
            self.assertEqual(count, 3)
            self.assertTrue(out_bif.is_file())
            # Original .trickplay sprite is kept intact
            self.assertTrue(tile_path.is_file())

    def test_run_convert_bif_dialog_single_file_smoke(self) -> None:
        import tempfile
        import script_tools
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Movie.mkv"
            video.write_bytes(b"")
            tp_dir = Path(tmp) / "Movie.trickplay" / "320 - 1x1 - 10000"
            tp_dir.mkdir(parents=True)
            Image.new("RGB", (320, 180), (10, 20, 30)).save(
                tp_dir / "0.jpg", format="JPEG"
            )

            fake_dialog = MagicMock()
            fake_dialog.select.return_value = 1  # Pick a single video file
            fake_dialog.browse.return_value = str(video)
            fake_progress = MagicMock()
            fake_progress.iscanceled.return_value = False

            with patch.object(script_tools.xbmcgui, "Dialog", return_value=fake_dialog), \
                    patch.object(
                        script_tools.xbmcgui, "DialogProgress", return_value=fake_progress
                    ), \
                    patch("pillow_installer.ensure_pillow_loaded", return_value=True), \
                    patch(
                        "generator_settings.read_generator_settings",
                        return_value=SimpleNamespace(library_path=""),
                    ), \
                    patch(
                        "generator_settings.read_runtime_settings",
                        return_value=SimpleNamespace(
                            preferred_width=320,
                            interval_ms=10000,
                            interval_preference="preferred",
                            auto_tile_grid=True,
                            manual_tile_grid="10x10",
                        ),
                    ):
                script_tools.run_convert_bif_dialog()

            out_bif = Path(tmp) / "Movie-320.bif"
            self.assertTrue(out_bif.is_file())
            fake_dialog.ok.assert_called_once()

    def test_run_convert_bif_dialog_folder_choice_uses_browse_library_folder(self) -> None:
        import tempfile
        import script_tools
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            show_dir = Path(tmp) / "MyShow"
            show_dir.mkdir()
            video = show_dir / "MyShow.S01E01.mkv"
            video.write_bytes(b"")
            tp_dir = show_dir / "MyShow.S01E01.trickplay" / "320 - 1x1 - 10000"
            tp_dir.mkdir(parents=True)
            Image.new("RGB", (320, 180), (50, 60, 70)).save(
                tp_dir / "0.jpg", format="JPEG"
            )

            fake_dialog = MagicMock()
            fake_dialog.select.return_value = 0  # Pick a movie or TV show folder
            fake_dialog.browseSingle.return_value = str(show_dir)
            fake_progress = MagicMock()
            fake_progress.iscanceled.return_value = False

            with patch.object(script_tools.xbmcgui, "Dialog", return_value=fake_dialog), \
                    patch(
                        "library_path_browse.xbmcgui.Dialog", return_value=fake_dialog
                    ), \
                    patch.object(
                        script_tools.xbmcgui, "DialogProgress", return_value=fake_progress
                    ), \
                    patch("pillow_installer.ensure_pillow_loaded", return_value=True), \
                    patch(
                        "trickplay_generator.iter_library_videos",
                        return_value=[str(video)],
                    ), \
                    patch(
                        "generator_settings.read_generator_settings",
                        return_value=SimpleNamespace(library_path=tmp),
                    ), \
                    patch(
                        "generator_settings.read_runtime_settings",
                        return_value=SimpleNamespace(
                            preferred_width=320,
                            interval_ms=10000,
                            interval_preference="preferred",
                            auto_tile_grid=True,
                            manual_tile_grid="10x10",
                        ),
                    ):
                script_tools.run_convert_bif_dialog()

            out_bif = show_dir / "MyShow.S01E01-320.bif"
            self.assertTrue(out_bif.is_file())
            fake_dialog.ok.assert_called_once()

    def test_has_generated_sidecar_respects_output_format(self) -> None:
        import tempfile
        import bif_format
        import trickplay_generator
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Ep1.mkv"
            video.write_bytes(b"")
            bif_path = Path(tmp) / "Ep1-320.bif"

            # Only .trickplay exists
            tp_dir = Path(tmp) / "Ep1.trickplay" / "320 - 10x10 - 10000"
            tp_dir.mkdir(parents=True)
            Image.new("RGB", (320, 180), (1, 2, 3)).save(tp_dir / "0.jpg", format="JPEG")

            self.assertTrue(
                trickplay_generator.has_generated_sidecar(
                    str(video), 320, "10x10", 10000, output_format="trickplay"
                )
            )
            self.assertFalse(
                trickplay_generator.has_generated_sidecar(
                    str(video), 320, "10x10", 10000, output_format="bif"
                )
            )
            self.assertFalse(
                trickplay_generator.has_generated_sidecar(
                    str(video), 320, "10x10", 10000, output_format="both"
                )
            )

            # Now create .bif as well
            import io
            buf = io.BytesIO()
            Image.new("RGB", (320, 180), (1, 2, 3)).save(buf, format="JPEG")
            bif_format.write_bif_file(str(bif_path), [buf.getvalue()], 10000)

            self.assertTrue(
                trickplay_generator.has_generated_sidecar(
                    str(video), 320, "10x10", 10000, output_format="bif"
                )
            )
            self.assertTrue(
                trickplay_generator.has_generated_sidecar(
                    str(video), 320, "10x10", 10000, output_format="both"
                )
            )


class HeadlessToolInstallTests(unittest.TestCase):
    def test_pillow_wheel_matches_compound_manylinux_tag_and_falls_back_to_latest(self) -> None:
        import tempfile
        import pillow_installer

        self.assertTrue(
            pillow_installer._wheel_matches(
                "pillow-13.0.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
                "cp314",
                ["manylinux_2_28_x86_64"],
            )
        )
        with patch.object(pillow_installer.sys, "platform", "linux"), \
                patch.object(pillow_installer.platform, "machine", return_value="x86_64"), \
                patch.object(pillow_installer, "_is_musl_linux", return_value=True):
            self.assertEqual(
                pillow_installer._platform_tag_candidates(),
                ["musllinux_1_2_x86_64", "musllinux_1_1_x86_64"],
            )

        pinned_payload = {"urls": []}
        latest_payload = {
            "info": {"version": "13.0.0"},
            "urls": [
                {
                    "packagetype": "bdist_wheel",
                    "filename": "pillow-13.0.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
                    "url": "https://files.pythonhosted.org/pillow-13.0.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(pillow_installer, "_python_tag", return_value="cp314"), \
                    patch.object(
                        pillow_installer,
                        "_platform_tag_candidates",
                        return_value=["manylinux_2_28_x86_64"],
                    ), \
                    patch.object(
                        pillow_installer,
                        "_fetch_pypi_payload",
                        side_effect=[pinned_payload, latest_payload],
                    ), \
                    patch.object(
                        pillow_installer, "default_pillow_site_packages", return_value=tmp
                    ), \
                    patch.object(pillow_installer, "_download"), \
                    patch.object(pillow_installer, "_install_wheel"), \
                    patch.object(
                        pillow_installer, "ensure_pillow_loaded", return_value=True
                    ):
                ok, detail = pillow_installer.install_pillow()
                self.assertTrue(ok)
                self.assertEqual(detail, "Pillow 13.0.0")

    def test_ffmpeg_install_root_uses_profile_when_storage_unwritable(self) -> None:
        import ffmpeg_tools

        with patch.object(ffmpeg_tools.sys, "platform", "linux"), \
                patch.object(
                    ffmpeg_tools.xbmcvfs,
                    "translatePath",
                    return_value="/data/.kodi/userdata/addon_data/service.trickplay/system/ffmpeg",
                ), \
                patch.object(
                    ffmpeg_tools, "_coreelec_ffmpeg_root_usable", return_value=False
                ):
            self.assertEqual(
                ffmpeg_tools.addon_ffmpeg_install_roots(),
                ("/data/.kodi/userdata/addon_data/service.trickplay/system/ffmpeg",),
            )

        with patch.object(ffmpeg_tools.sys, "platform", "linux"), \
                patch.object(
                    ffmpeg_tools.xbmcvfs,
                    "translatePath",
                    return_value="/storage/.kodi/userdata/addon_data/service.trickplay/system/ffmpeg",
                ), \
                patch.object(
                    ffmpeg_tools, "_coreelec_ffmpeg_root_usable", return_value=True
                ):
            self.assertEqual(
                ffmpeg_tools.addon_ffmpeg_install_roots()[0],
                "/storage/.kodi/system/ffmpeg",
            )

    def test_generator_worker_dedupes_unchanged_queue_snapshots(self) -> None:
        import generator_worker

        worker = generator_worker.GeneratorWorker()
        with patch.object(generator_worker, "write_queue_snapshot") as mock_write:
            worker._publish_status()
            worker._publish_status()
            mock_write.assert_called_once()

    def test_close_process_pipes_closes_all_streams_safely(self) -> None:
        import ffmpeg_tools

        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.stdout.close.side_effect = OSError("already closed")
        proc.stderr = MagicMock()

        ffmpeg_tools.close_process_pipes(None, proc)
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()
        proc.stderr.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
