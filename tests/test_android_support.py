"""Android: use the Pillow that comes with Kodi, and never offer downloads that cannot run."""

from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.kodi_test_stubs import install_kodi_stubs

install_kodi_stubs()

import hdr_ffmpeg_installer  # noqa: E402
import pillow_installer  # noqa: E402
import script_tools  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _on_android(test: unittest.TestCase, machine: str = "armv7l") -> None:
    """Python on Android reports a plain Linux with this processor name."""
    patches = [
        patch.object(module, "is_android", return_value=True)
        for module in (pillow_installer, hdr_ffmpeg_installer, script_tools)
    ]
    patches.append(patch("platform.machine", return_value=machine))
    patches.append(patch("sys.platform", "linux"))
    for item in patches:
        item.start()
        test.addCleanup(item.stop)


class AndroidDetectionTests(unittest.TestCase):
    def test_kodi_tells_whether_this_is_android(self) -> None:
        import kodi_platform

        for answer, expected in ((True, True), (1, True), (False, False), (0, False)):
            with self.subTest(answer=answer), patch.object(
                kodi_platform.xbmc, "getCondVisibility", return_value=answer
            ) as ask:
                self.assertIs(kodi_platform.is_android(), expected)
                ask.assert_called_once_with("System.Platform.Android")


class KodiPillowTests(unittest.TestCase):
    def test_the_addon_asks_kodi_for_its_own_pillow(self) -> None:
        imports = {
            node.get("addon"): node for node in ET.parse(ROOT / "addon.xml").iter("import")
        }
        self.assertIn("script.module.pil", imports)

    def test_no_wheel_is_looked_up_on_android(self) -> None:
        for machine in ("armv7l", "armv8l", "aarch64", "x86_64"):
            with self.subTest(machine=machine):
                _on_android(self, machine)
                self.assertEqual(pillow_installer._platform_tag_candidates(), [])
                with patch.object(pillow_installer.urllib.request, "urlopen") as urlopen:
                    ok, detail = pillow_installer.install_pillow()
                self.assertFalse(ok)
                self.assertIn("unsupported platform", detail)
                urlopen.assert_not_called()

    def test_a_wheel_from_an_earlier_version_is_not_used_on_android(self) -> None:
        _on_android(self, "aarch64")
        with patch.object(pillow_installer.os.path, "isdir", return_value=True):
            self.assertIsNone(pillow_installer._addon_pillow_dir())

    def test_a_missing_pillow_does_not_add_the_wheel_folder_on_android(self) -> None:
        _on_android(self)
        with patch.object(pillow_installer, "_pillow_available", None), patch.object(
            pillow_installer, "_register_site_packages"
        ) as register, patch.dict("sys.modules", {"PIL": None}):
            self.assertFalse(pillow_installer.ensure_pillow_loaded())
        register.assert_not_called()

    def test_other_systems_still_get_a_wheel(self) -> None:
        with patch.object(pillow_installer, "is_android", return_value=False), patch(
            "platform.machine", return_value="aarch64"
        ), patch("sys.platform", "linux"), patch.object(
            pillow_installer, "_is_musl_linux", return_value=False
        ):
            self.assertIn("manylinux2014_aarch64", pillow_installer._platform_tag_candidates())


class PlaybackQuestionTests(unittest.TestCase):
    def _ask(self, android: bool) -> MagicMock:
        import service

        fake = SimpleNamespace(
            _preview_tools_install_prompt_done=False,
            _preview_tools_install_prompt_pending=True,
            player=SimpleNamespace(isPlayingVideo=lambda: True),
            _preview_allowed=lambda: True,
        )
        dialog = MagicMock()
        dialog.return_value.yesno.return_value = False
        with patch.object(service, "is_android", return_value=android), patch.object(
            service.xbmcgui, "Dialog", dialog
        ), patch.object(pillow_installer, "should_offer_pillow_download", return_value=True):
            service.TrickplayService._maybe_prompt_preview_tools_install(fake)
        self.assertTrue(fake._preview_tools_install_prompt_done)
        return dialog

    def test_android_is_not_asked_to_download_pillow_during_playback(self) -> None:
        self._ask(android=True).assert_not_called()

    def test_other_systems_are_still_asked(self) -> None:
        self._ask(android=False).return_value.yesno.assert_called_once()


class FfmpegOnAndroidTests(unittest.TestCase):
    def test_no_download_address_on_android(self) -> None:
        for machine in ("armv7l", "aarch64", "x86_64"):
            with self.subTest(machine=machine):
                _on_android(self, machine)
                self.assertEqual(
                    hdr_ffmpeg_installer._ffmpeg_download_candidates_for_platform(), []
                )
                self.assertIsNone(hdr_ffmpeg_installer._dovi_tool_download_url_for_platform())

    def test_the_generator_tools_say_once_that_nothing_can_be_installed(self) -> None:
        _on_android(self, "aarch64")
        gui = MagicMock()
        texts = {
            name: name
            for name in (
                "title base_ffmpeg_prompt_yes hdr_ffmpeg_prompt_yes dovi_prompt_yes prompt_no "
                "download_yes base_ffmpeg_progress_title hdr_ffmpeg_progress_title "
                "dovi_progress_title ffmpeg_unsupported_message dovi_unsupported_message "
                "base_ffmpeg_failed_message hdr_ffmpeg_failed_message dovi_failed_message "
                "base_ffmpeg_success_message hdr_ffmpeg_success_message dovi_success_message"
            ).split()
        }
        with patch.dict("sys.modules", {"xbmcgui": gui}), patch.object(
            hdr_ffmpeg_installer, "should_offer_ffmpeg_download", return_value=True
        ), patch.object(
            hdr_ffmpeg_installer, "should_offer_dovi_tool_download", return_value=True
        ), patch.object(hdr_ffmpeg_installer, "_remove_broken_dovi_tool_at_dest"), patch.object(
            hdr_ffmpeg_installer, "migrate_legacy_dovi_tool_if_needed"
        ):
            hdr_ffmpeg_installer.prompt_and_install_generator_tools(
                hdr_tone_map_enabled=True, hdr_dovi_tool_fallback_enabled=True, **texts
            )
        gui.Dialog.return_value.ok.assert_called_once_with("title", "ffmpeg_unsupported_message")
        gui.Dialog.return_value.yesno.assert_not_called()

    def _install_tools(self, android: bool) -> tuple[MagicMock, MagicMock]:
        settings = MagicMock(enabled=True, hdr_tone_map=True, ffmpeg_path="")
        with patch.object(script_tools, "is_android", return_value=android), patch.object(
            script_tools, "read_generator_settings", return_value=settings
        ), patch.object(
            script_tools, "should_offer_pillow_download", return_value=False
        ), patch(
            "pillow_installer.should_offer_pillow_download", return_value=False
        ), patch.object(
            script_tools, "generator_install_tools_needed", return_value=True
        ), patch.object(
            hdr_ffmpeg_installer, "generator_install_tools_needed", return_value=True
        ), patch.object(
            script_tools, "prompt_and_install_generator_tools"
        ) as generator, patch.object(script_tools, "xbmcgui") as gui:
            script_tools.run_install_tools_dialog()
        return generator, gui

    def test_install_preview_tools_leaves_ffmpeg_out_on_android(self) -> None:
        generator, gui = self._install_tools(android=True)
        generator.assert_not_called()
        gui.Dialog.return_value.notification.assert_called_once()

    def test_install_preview_tools_still_offers_ffmpeg_elsewhere(self) -> None:
        generator, _gui = self._install_tools(android=False)
        generator.assert_called_once()


if __name__ == "__main__":
    unittest.main()
