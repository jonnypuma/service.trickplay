"""Unit tests for v9.7.0 features: .bif validation & repair, 3-up filmstrip toggle,
multi-root & Kodi sources discovery, quiet-hours schedule & low-priority subprocesses,
Linux/Docker mount mapping, and .bif/playback telemetry.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _ensure_stubs() -> None:
    if "xbmc" not in sys.modules:
        xbmc_mod = MagicMock()
        xbmc_mod.LOGINFO = 1
        xbmc_mod.LOGWARNING = 2
        xbmc_mod.LOGERROR = 3
        xbmc_mod.getCondVisibility = MagicMock(return_value=False)
        sys.modules["xbmc"] = xbmc_mod
    if "xbmcaddon" not in sys.modules:
        sys.modules["xbmcaddon"] = MagicMock()
    if "xbmcgui" not in sys.modules:
        sys.modules["xbmcgui"] = MagicMock()
    if "xbmcvfs" not in sys.modules:
        vfs_mod = MagicMock()
        vfs_mod.translatePath = lambda p: p
        vfs_mod.exists = os.path.exists
        vfs_mod.delete = lambda p: (os.remove(p) or True) if os.path.isfile(p) else False
        sys.modules["xbmcvfs"] = vfs_mod


_ensure_stubs()


def _jpeg_bytes(color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class BifValidationAndRepairTests(unittest.TestCase):
    def test_validate_bif_file_detects_valid_and_corrupt_bifs(self) -> None:
        import bif_format
        import trickplay_validation

        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "Movie-320.bif"
            self.assertTrue(
                bif_format.write_bif_file(str(good), [_jpeg_bytes(), _jpeg_bytes((90, 20, 30))], 10000)
            )
            ok, reason, count = trickplay_validation.validate_bif_file(str(good))
            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertEqual(count, 2)

            bad = Path(tmp) / "Broken-320.bif"
            bad.write_bytes(b"not-a-valid-bif")
            ok2, reason2, count2 = trickplay_validation.validate_bif_file(str(bad))
            self.assertFalse(ok2)
            self.assertIn("invalid", reason2)
            self.assertEqual(count2, 0)

    def test_repair_corrupt_bif_re_converts_from_trickplay_without_ffmpeg(self) -> None:
        import bif_format
        import trickplay_validation
        from generator_settings import GeneratorSettings

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "Ep1.mkv"
            video.write_bytes(b"video")
            tp_dir = Path(tmp) / "Ep1.trickplay" / "320 - 2x2 - 10000"
            tp_dir.mkdir(parents=True)
            sprite = Image.new("RGB", (640, 360), (50, 90, 130))
            sprite.save(tp_dir / "0.jpg", format="JPEG", quality=85)

            corrupt_bif = Path(tmp) / "Ep1-320.bif"
            corrupt_bif.write_bytes(b"corrupt")

            item = trickplay_validation.SidecarValidation(
                media_path=str(video),
                sidecar_dir=str(tp_dir),
                expected_tiles=1,
                present_tiles=1,
                bif_path=str(corrupt_bif),
                bif_invalid=True,
                reason="invalid or empty .bif header/index",
            )
            settings = GeneratorSettings(
                tile_width=320, grid="2x2", interval_ms=10000, output_format="both"
            )

            def _os_listdir(path: str):
                entries = os.listdir(path)
                return (
                    [e for e in entries if os.path.isdir(os.path.join(path, e))],
                    [e for e in entries if os.path.isfile(os.path.join(path, e))],
                )

            with (
                patch("xbmcvfs.exists", side_effect=os.path.exists),
                patch("xbmcvfs.listdir", side_effect=_os_listdir),
                patch.object(
                    trickplay_validation,
                    "generate_trickplay_for_media",
                    side_effect=AssertionError("should fast-path convert without ffmpeg"),
                ),
            ):
                results = trickplay_validation.repair_invalid((item,), settings)

            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].success)
            ok, _reason, count = trickplay_validation.validate_bif_file(str(corrupt_bif))
            self.assertTrue(ok)
            self.assertEqual(count, 4)


class FilmstripSnippetTests(unittest.TestCase):
    def test_universal_snippet_contains_filmstrip_controls_and_valid_xml(self) -> None:
        snippet = REPO_ROOT / "resources" / "skin-snippet" / "DialogSeekBar-universal-dynamic.xml"
        root = ET.fromstring(snippet.read_bytes())
        ids = {elem.attrib.get("id") for elem in root.iter("control")}
        self.assertIn("94107", ids)
        self.assertIn("94108", ids)
        text = snippet.read_text(encoding="utf-8")
        self.assertIn("Trickplay.ShowFilmstrip", text)
        self.assertIn("Trickplay.PreviewPrevThumb", text)
        self.assertIn("Trickplay.PreviewNextThumb", text)

    def test_placement_properties_include_filmstrip_geometry(self) -> None:
        import preview_dialog
        from trickplay_resolver import TrickplayLookup

        ctrl = preview_dialog.PreviewDialogController("/addon")
        lookup = TrickplayLookup(
            tile_path="/m/a.bif",
            col=1,
            row=0,
            thumb_width=320,
            thumb_height=180,
            thumb_index=1,
            target_second=10,
        )
        props = ctrl._placement_properties(lookup, 600, None)
        self.assertIn(preview_dialog.PROP_PREVIEW_SIDE_W, props)
        self.assertIn(preview_dialog.PROP_PREVIEW_SIDE_H, props)
        self.assertIn(preview_dialog.PROP_PREVIEW_PREV_LEFT, props)
        self.assertIn(preview_dialog.PROP_PREVIEW_NEXT_LEFT, props)
        self.assertLess(int(props[preview_dialog.PROP_PREVIEW_PREV_LEFT]), 0)
        self.assertGreater(int(props[preview_dialog.PROP_PREVIEW_NEXT_LEFT]), 0)


class MultiRootScheduleAndMountMapTests(unittest.TestCase):
    def test_resolve_library_roots_combines_primary_extra_and_kodi_sources(self) -> None:
        import generator_settings

        settings = generator_settings.GeneratorSettings(
            library_path="nfs://192.168.0.3/Media1/Movies",
            extra_library_paths="nfs://192.168.0.3/Media2/TV;nfs://192.168.0.3/Media1/Movies/",
            use_kodi_video_sources=True,
        )
        rpc_response = json.dumps(
            {
                "result": {
                    "sources": [
                        {"file": "nfs://192.168.0.3/Media2/TV/"},
                        {"file": "multipath://smb%3A%2F%2Fnas%2FAnime%2F/smb%3A%2F%2Fnas%2FDocs%2F"},
                    ]
                }
            }
        )
        with patch("xbmc.executeJSONRPC", return_value=rpc_response):
            roots = generator_settings.resolve_library_roots(settings)

        self.assertEqual(
            roots,
            (
                "nfs://192.168.0.3/Media1/Movies",
                "nfs://192.168.0.3/Media2/TV",
                "smb://nas/Anime/",
                "smb://nas/Docs/",
            ),
        )

    def test_schedule_window_daytime_and_overnight_wrap(self) -> None:
        import generator_settings

        disabled = generator_settings.GeneratorSettings(schedule_enabled=False)
        self.assertTrue(generator_settings.is_within_schedule_window(disabled, now_hour=15))

        daytime = generator_settings.GeneratorSettings(
            schedule_enabled=True, schedule_start_hour=2, schedule_end_hour=7
        )
        self.assertTrue(generator_settings.is_within_schedule_window(daytime, now_hour=2))
        self.assertTrue(generator_settings.is_within_schedule_window(daytime, now_hour=6))
        self.assertFalse(generator_settings.is_within_schedule_window(daytime, now_hour=7))
        self.assertFalse(generator_settings.is_within_schedule_window(daytime, now_hour=20))

        overnight = generator_settings.GeneratorSettings(
            schedule_enabled=True, schedule_start_hour=23, schedule_end_hour=6
        )
        self.assertTrue(generator_settings.is_within_schedule_window(overnight, now_hour=23))
        self.assertTrue(generator_settings.is_within_schedule_window(overnight, now_hour=3))
        self.assertFalse(generator_settings.is_within_schedule_window(overnight, now_hour=12))

    def test_subprocess_background_kwargs_sets_low_priority(self) -> None:
        import ffmpeg_tools

        with patch.object(ffmpeg_tools.sys, "platform", "win32"):
            kw = ffmpeg_tools.subprocess_background_kwargs(low_priority=True)
            self.assertTrue(kw["creationflags"] & ffmpeg_tools._WIN_BELOW_NORMAL_PRIORITY_CLASS)
            kw_off = ffmpeg_tools.subprocess_background_kwargs(low_priority=False)
            self.assertFalse(kw_off["creationflags"] & ffmpeg_tools._WIN_BELOW_NORMAL_PRIORITY_CLASS)

    def test_vfs_mount_map_resolves_longest_prefix_first(self) -> None:
        import vfs_paths

        raw_map = (
            "nfs://192.168.0.3/Media2=/media/Media2;"
            "nfs://192.168.0.3/Media2/TV=/mnt/tv_fast"
        )
        mapped_tv = vfs_paths.map_vfs_to_local_mount(
            "nfs://192.168.0.3/Media2/TV/Show/Ep1.mkv", raw_map=raw_map
        )
        self.assertEqual(mapped_tv, os.path.join("/mnt/tv_fast", "Show", "Ep1.mkv"))

        mapped_movies = vfs_paths.map_vfs_to_local_mount(
            "nfs://192.168.0.3/Media2/Movies/Film.mkv", raw_map=raw_map
        )
        self.assertEqual(mapped_movies, os.path.join("/media/Media2", "Movies", "Film.mkv"))


class TelemetryTests(unittest.TestCase):
    def test_health_report_and_diagnostic_report_include_telemetry(self) -> None:
        import addon_health
        import diagnostic_report

        health = addon_health.AddonHealth(
            skin_id="skin.aeon.fuse",
            skin_name="Aeon Fuse",
            profile_label="Aeon Fuse",
            snippet_file="DialogSeekBar-universal-dynamic.xml",
            target_xml="DialogSeekBar.xml",
            snippet_state="installed",
            pillow_ok=True,
            ffmpeg="ffmpeg OK",
            overlay_revision=10,
        )
        fake_telem = {
            "prefer_bif": True,
            "auto_convert_bif": True,
            "active_format": ".bif (RAM)",
            "avg_scrub_latency_ms": 4,
            "scrub_samples": 12,
        }
        with patch.object(addon_health, "collect_playback_telemetry", return_value=fake_telem):
            report_text = addon_health.format_health_report(health)
        self.assertIn("Prefer .bif: on (auto-convert: on)", report_text)
        self.assertIn("Active/last format: .bif (RAM)", report_text)
        self.assertIn("4 ms avg (12 sample(s))", report_text)

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "diagnostic-report.txt"
            with (
                patch.object(diagnostic_report, "_local_report_path", return_value=str(out_file)),
                patch.object(diagnostic_report, "collect_addon_health", return_value=health),
                patch.object(diagnostic_report, "collect_playback_telemetry", return_value=fake_telem),
                patch.object(addon_health, "collect_playback_telemetry", return_value=fake_telem),
            ):
                written = diagnostic_report.write_diagnostic_report()
            payload = json.loads(Path(written).read_text(encoding="utf-8"))
            self.assertEqual(payload["playback_telemetry"]["active_format"], ".bif (RAM)")
            self.assertIn("privacy", payload)


if __name__ == "__main__":
    unittest.main()
