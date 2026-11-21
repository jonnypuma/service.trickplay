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
        with (
            patch.object(preview_dialog, "HOME_WINDOW", fake_home),
            patch.object(
                preview_dialog,
                "_seekbar_window_unconditional",
                return_value=fake_seekbar,
            ) as mock_win,
        ):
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
        with (
            patch.object(
                snippet_nudge, "auto_reapply_skin_snippet_enabled", return_value=True
            ),
            patch.object(snippet_nudge, "_addon", return_value=fake_addon),
            patch.object(
                skin_snippet_installer, "build_install_plan", return_value=["plan"]
            ),
            patch.object(
                skin_snippet_installer,
                "plan_has_installable_targets",
                return_value=True,
            ),
            patch.object(
                skin_snippet_installer, "execute_install_plan", return_value=["ok"]
            ),
            patch.object(
                skin_snippet_installer,
                "summarize_outcomes",
                return_value=(1, 0, 0, 1),
            ),
            patch.object(
                skin_snippet_installer, "schedule_skin_reload"
            ) as mock_reload,
        ):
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
        ):
            self.assertIn(expected, setting_ids)

        for po_rel in (
            Path("resources") / "language" / "English" / "strings.po",
            Path("resources") / "language" / "resource.language.en_gb" / "strings.po",
        ):
            po_text = (ROOT / po_rel).read_text(encoding="utf-8")
            for sid in range(32269, 32282):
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

        with (
            patch.object(preview_overlay, "preview_display_mode", return_value="auto"),
            patch.object(preview_overlay, "_active_skin_has_snippet", return_value=True),
        ):
            self.assertTrue(preview_overlay.should_use_builtin_overlay())
            self.assertTrue(preview_overlay.can_fallback_to_skin_snippet())

        with (
            patch.object(preview_overlay, "preview_display_mode", return_value="auto"),
            patch.object(preview_overlay, "_active_skin_has_snippet", return_value=False),
        ):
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
        fake_image = MagicMock()
        fake_label = MagicMock()

        overlay = preview_overlay.BuiltInPreviewOverlay("/addon")
        with (
            patch.object(preview_overlay, "blocking_dialog_visible", return_value=False),
            patch.object(
                preview_overlay, "_fullscreen_video_window", return_value=fake_window
            ),
            patch.object(
                preview_overlay.xbmcgui, "ControlImage", return_value=fake_image
            ) as mock_img_cls,
            patch.object(
                preview_overlay.xbmcgui, "ControlLabel", return_value=fake_label
            ) as mock_lbl_cls,
        ):
            self.assertTrue(overlay.show_or_update(state))
            self.assertTrue(overlay.is_visible)
            fake_window.addControls.assert_called_once_with([fake_image, fake_label])
            # 1920x1080 -> 1280x720 scaling (2/3)
            img_args = mock_img_cls.call_args[0]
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
            fake_image.setImage.assert_called_once_with("/tmp/thumb2.jpg", False)
            fake_label.setLabel.assert_called_once_with("13:00 (+1:30)")

        with patch.object(preview_overlay, "blocking_dialog_visible", return_value=True):
            self.assertFalse(overlay.show_or_update(state))
            self.assertFalse(overlay.is_visible)
            fake_window.removeControls.assert_called_once_with([fake_image, fake_label])

    def test_live_preview_paths_are_monotonic_and_pruned(self) -> None:
        import os
        import tempfile
        import thumb_cropper

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(thumb_cropper, "TEMP_DIR", tmp),
                patch.object(thumb_cropper, "_live_ring", thumb_cropper.deque()),
            ):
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
        with (
            patch.object(SkinProfile, "full_osd_visible", return_value=False),
            patch.object(
                xbmc,
                "getCondVisibility",
                side_effect=lambda expr: expr == "Skin.HasSetting(aeon.vglass)",
            ),
        ):
            self.assertEqual(AEON_FUSE.active_seekbar(), (292, 912, 1330))

        # Big OSD (Aeon / VGlass)
        with (
            patch.object(SkinProfile, "full_osd_visible", return_value=True),
            patch.object(xbmc, "getCondVisibility", return_value=False),
        ):
            self.assertEqual(AEON_FUSE.active_seekbar(), (560, 740, 1300))

        # Big OSD (Fused Glass)
        with (
            patch.object(SkinProfile, "full_osd_visible", return_value=True),
            patch.object(
                xbmc,
                "getCondVisibility",
                side_effect=lambda expr: expr == "Skin.HasSetting(aeon.fglass)",
            ),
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
        with (
            patch.object(osd_layout, "active_profile", return_value=AEON_FUSE),
            patch("skin_profiles.active_profile", return_value=AEON_FUSE),
            patch.object(SkinProfile, "active_seekbar", return_value=(292, 912, 1330)),
            patch.object(preview_dialog, "_set_properties"),
            patch.object(controller, "_sync_overlay") as mock_sync,
        ):
            controller._publish_preview_state(lookup, 600, "/tmp/thumb.jpg")
            small_top = controller._last_placement.top

            # Still small OSD -> no refresh needed
            self.assertFalse(controller.refresh_placement_if_needed())

        with (
            patch.object(osd_layout, "active_profile", return_value=AEON_FUSE),
            patch("skin_profiles.active_profile", return_value=AEON_FUSE),
            patch.object(SkinProfile, "active_seekbar", return_value=(560, 740, 1300)),
            patch.object(preview_dialog, "_set_properties"),
            patch.object(controller, "_sync_overlay") as mock_sync,
        ):
            # Switched to big OSD -> repositions immediately
            self.assertTrue(controller.refresh_placement_if_needed())
            big_top = controller._last_placement.top
            self.assertLess(big_top, small_top)
            mock_sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()
