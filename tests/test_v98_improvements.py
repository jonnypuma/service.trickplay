"""Unit tests for v9.8.0: .bif validation without RAM preload, playback-stop RAM clear,
build_zip --unversioned / --skippyrepo, and extracted dovi_helper / generator_extractors.
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tempfile
import unittest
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
        sys.modules["xbmcvfs"] = vfs_mod


_ensure_stubs()


def _jpeg_bytes(color: tuple[int, int, int] = (20, 60, 100)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class BifRamManagementTests(unittest.TestCase):
    def test_validate_bif_file_does_not_preload_ram_and_clear_releases_ram(self) -> None:
        import bif_format
        import trickplay_validation

        bif_format.clear_bif_ram_cache()
        with tempfile.TemporaryDirectory() as tmp:
            bif_path = str(Path(tmp) / "Film-320.bif")
            self.assertTrue(
                bif_format.write_bif_file(bif_path, [_jpeg_bytes(), _jpeg_bytes((80, 30, 10))], 10000)
            )
            with patch.object(
                bif_format,
                "warm_bif_in_ram",
                side_effect=AssertionError("validation must not preload full .bif into RAM"),
            ):
                ok, reason, count = trickplay_validation.validate_bif_file(bif_path)
            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertEqual(count, 2)
            self.assertFalse(bif_format.is_bif_warm_in_ram(bif_path))

            # Explicit playback warming loads into RAM, clear_bif_ram_cache releases it.
            self.assertTrue(bif_format.warm_bif_in_ram(bif_path))
            self.assertTrue(bif_format.is_bif_warm_in_ram(bif_path))
            bif_format.clear_bif_ram_cache()
            self.assertFalse(bif_format.is_bif_warm_in_ram(bif_path))


class BuildZipReleaseAndSkippyRepoTests(unittest.TestCase):
    def test_unversioned_and_skippyrepo_sync_updates_addons_xml_and_md5(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import build_zip

        addon_id, version = build_zip.read_addon_metadata(REPO_ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Unversioned release zip
            unver = build_zip.build_addon_zip(REPO_ROOT, out_dir=tmp_path, unversioned=True)
            self.assertEqual(unver.name, f"{addon_id}.zip")
            self.assertTrue(unver.is_file())

            # 2. Skippyrepo sync (with old zip to prune + addons.xml to update)
            fake_repo = tmp_path / "repository.skippyrepo"
            zips_dir = fake_repo / "zips" / addon_id
            zips_dir.mkdir(parents=True)
            old_zip = zips_dir / f"{addon_id}-0.0.1.zip"
            old_zip.write_bytes(b"old")
            addons_xml = fake_repo / "addons.xml"
            addons_xml.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                "<addons>\n"
                f'<addon id="{addon_id}" name="Old" version="0.0.1"></addon>\n'
                "</addons>\n",
                encoding="utf-8",
            )

            out_zip = build_zip.sync_to_skippyrepo(REPO_ROOT, fake_repo, prune_old=True)
            self.assertEqual(out_zip.name, f"{addon_id}-{version}.zip")
            self.assertTrue(out_zip.is_file())
            self.assertFalse(old_zip.exists())

            updated_xml = addons_xml.read_text(encoding="utf-8")
            self.assertIn(f'version="{version}"', updated_xml)
            md5_expected = hashlib.md5(addons_xml.read_bytes()).hexdigest()
            self.assertEqual(
                (fake_repo / "addons.xml.md5").read_text(encoding="utf-8"),
                md5_expected,
            )


class ModuleExtractionCompatTests(unittest.TestCase):
    def test_extracted_modules_import_and_reexport_cleanly(self) -> None:
        import dovi_helper
        import generator_extractors
        import hdr_tone_map
        import trickplay_generator

        self.assertIs(hdr_tone_map.find_dovi_tool, dovi_helper.find_dovi_tool)
        self.assertIs(hdr_tone_map.is_dv_profile_5, dovi_helper.is_dv_profile_5)
        self.assertIs(
            hdr_tone_map.prepare_dovi_zscale_media,
            dovi_helper.prepare_dovi_zscale_media,
        )
        self.assertIs(
            trickplay_generator.HwExtractState,
            generator_extractors.HwExtractState,
        )
        self.assertIs(
            trickplay_generator._extract_tile_fast_seek,
            generator_extractors._extract_tile_fast_seek,
        )


if __name__ == "__main__":
    unittest.main()
