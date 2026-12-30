"""New trickplay images for a video replace the local copies of the old ones."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "tests")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from kodi_test_stubs import install_kodi_stubs  # noqa: E402

install_kodi_stubs()

import service  # noqa: E402
import thumb_cropper  # noqa: E402


class StaleCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = Path(folder.name, "temp")
        self.temp.mkdir()
        self.source = Path(folder.name, "0.jpg")
        self.stats = 0
        self.copies = 0

        def stat(path: str):
            self.stats += 1
            if not os.path.exists(path):  # Kodi gives zeros, not an error
                return types.SimpleNamespace(st_mtime=lambda: 0, st_size=lambda: 0)
            found = os.stat(path)
            return types.SimpleNamespace(
                st_mtime=lambda: int(found.st_mtime), st_size=lambda: found.st_size
            )

        def copy(source: str, target: str) -> bool:
            self.copies += 1
            Path(target).write_bytes(Path(source).read_bytes())
            return True

        for patcher in (
            patch.object(thumb_cropper, "TEMP_DIR", str(self.temp)),
            patch.object(thumb_cropper, "CACHE_DIR", str(self.temp)),
            patch.object(thumb_cropper, "_ensure_dir", lambda path: None),
            patch.object(thumb_cropper.xbmcvfs, "Stat", stat, create=True),
            patch.object(thumb_cropper.xbmcvfs, "copy", copy, create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.restart()
        self.addCleanup(self.restart)
        self.write(b"old picture", hours_ago=50)

    def restart(self) -> None:
        """What a restart of Kodi forgets."""
        thumb_cropper._prepared_temp_tiles.clear()
        thumb_cropper._clear_memory_cache_index()

    def next_video(self) -> None:
        thumb_cropper.end_tile_copy_session()

    def write(self, data: bytes, hours_ago: float = 0) -> None:
        self.source.write_bytes(data)
        made = time.time() - hours_ago * 3600
        os.utime(self.source, (made, made))

    def shown(self) -> bytes:
        return Path(thumb_cropper.temp_tile_copy(str(self.source))).read_bytes()

    def age_copy(self, hours_ago: float) -> None:
        used = time.time() - hours_ago * 3600
        for path in self.temp.iterdir():
            os.utime(path, (used, used))

    def test_new_images_after_a_restart_or_on_the_next_video(self) -> None:
        for forget in (self.restart, self.next_video):
            for name, data, hours_ago in (
                ("other size", b"a new picture", 0),
                ("other size, old date", b"restored picture", 90),
                ("same size, newer", b"new picture", 1),
            ):
                with self.subTest(name, forget=forget.__name__):
                    self.write(b"old picture", hours_ago=50)
                    self.next_video()
                    self.assertEqual(self.shown(), b"old picture")
                    self.age_copy(40)
                    self.write(data, hours_ago)
                    forget()
                    self.assertEqual(self.shown(), data)
                    for path in self.temp.iterdir():
                        path.unlink()

    def test_unchanged_images_are_copied_once(self) -> None:
        for forget in (self.restart, self.next_video, self.restart):
            self.assertEqual(self.shown(), b"old picture")
            forget()
        self.assertEqual(self.copies, 1)

    def test_original_is_looked_up_once_per_video(self) -> None:
        for _ in range(20):
            self.shown()
        self.assertEqual(self.stats, 1)

    def test_copy_is_used_when_the_original_cannot_be_read(self) -> None:
        self.shown()
        self.source.unlink()
        self.next_video()
        self.assertEqual(self.shown(), b"old picture")

    def test_half_copied_tile_is_repaired(self) -> None:
        copy = Path(thumb_cropper.temp_tile_copy(str(self.source)))
        copy.write_bytes(b"old p")
        self.restart()
        self.assertEqual(self.shown(), b"old picture")

    def test_failed_copy_does_not_bring_the_old_picture_back(self) -> None:
        self.shown()
        self.write(b"a new picture")
        self.next_video()
        with (
            patch.object(thumb_cropper.xbmcvfs, "copy", lambda source, target: False),
            patch.object(thumb_cropper, "_read_file_bytes", return_value=b""),
        ):
            self.assertIsNone(thumb_cropper.temp_tile_copy(str(self.source)))
        self.assertEqual(self.shown(), b"a new picture")

    def test_previews_cut_from_an_old_copy_are_not_used(self) -> None:
        """Up to 9.8.1 they were stored under the date and size of the new images."""
        mtime, size = thumb_cropper._source_fingerprint(str(self.source))
        name = hashlib.sha1(f"v4|{self.source}|1|2|320|180|{mtime}|{size}".encode()).hexdigest()
        (self.temp / f"{name}.jpg").write_bytes(b"wrong preview")
        self.assertIsNone(
            thumb_cropper.get_cached_thumb_path(str(self.source), 1, 2, 320, 180)
        )

    def test_service_forgets_the_originals_between_videos(self) -> None:
        with patch.object(service, "end_tile_copy_session") as forget:
            service.TrickplayService.reset_playback_state(MagicMock())
        forget.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
