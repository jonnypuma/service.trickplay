"""Local copies of sprite tiles are cleaned up; before 9.9.0 they piled up forever."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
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
from prefetch_settings import PrefetchSettings  # noqa: E402

HALF_MB = 512 * 1024
NOW = time.time()


class TileCopyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.media = Path(folder.name, "media")
        self.temp = Path(folder.name, "temp")
        self.media.mkdir()
        self.temp.mkdir()
        for name, value in (
            ("TEMP_DIR", str(self.temp)),
            ("_ensure_dir", lambda path: None),
            ("_source_fingerprint", lambda path: (1.0, HALF_MB)),
        ):
            patcher = patch.object(thumb_cropper, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        copier = patch.object(
            thumb_cropper.xbmcvfs,
            "copy",
            lambda source, target: Path(target).write_bytes(Path(source).read_bytes()),
            create=True,
        )
        copier.start()
        self.addCleanup(copier.stop)
        self.new_session()
        self.addCleanup(self.new_session)

    def new_session(self) -> None:
        """What a restart of the add-on forgets."""
        thumb_cropper.set_tiles_in_use(())
        thumb_cropper._prepared_temp_tiles.clear()
        thumb_cropper._cache_touch_at.clear()

    def copy_tile(self, name: str, hours_ago: float) -> str:
        """Copy a tile of half a megabyte, last used so long ago."""
        source = self.media / name
        source.write_bytes(b"x" * HALF_MB)
        copy = thumb_cropper.temp_tile_copy(str(source))
        used = NOW - hours_ago * 3600
        os.utime(copy, (used, used))
        return copy


class PruneTests(TileCopyTestCase):
    def test_longest_unused_copies_go_first(self) -> None:
        copies = [self.copy_tile(f"{age}.jpg", age) for age in (5, 1, 4, 2, 3)]
        self.assertEqual(thumb_cropper.prune_tile_copies(1), 3)
        self.assertEqual(
            [os.path.exists(copy) for copy in copies], [False, True, False, True, False]
        )

    def test_nothing_goes_below_the_limit_or_without_one(self) -> None:
        for age in range(4):
            self.copy_tile(f"{age}.jpg", age)
        for limit in (2, 0):
            with self.subTest(limit):
                self.assertEqual(thumb_cropper.prune_tile_copies(limit), 0)
        self.assertEqual(len(list(self.temp.iterdir())), 4)

    def test_missing_folder(self) -> None:
        with patch.object(thumb_cropper, "TEMP_DIR", str(self.temp / "gone")):
            self.assertEqual(thumb_cropper.prune_tile_copies(1), 0)

    def test_tiles_of_the_playing_video_stay(self) -> None:
        playing = [self.copy_tile(f"playing{n}.jpg", 50 + n) for n in range(4)]
        others = [self.copy_tile(f"other{n}.jpg", n) for n in range(2)]
        thumb_cropper.set_tiles_in_use(
            [str(self.media / f"playing{n}.jpg") for n in range(4)]
        )
        thumb_cropper.prune_tile_copies(1)
        self.assertTrue(all(map(os.path.exists, playing)))
        self.assertFalse(any(map(os.path.exists, others)))

    def test_other_files_and_folders_stay(self) -> None:
        kept = [self.temp / "generate" / "a.jpg", self.temp / "live" / "b.jpg", self.temp / "c.txt"]
        for path in kept:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"x" * HALF_MB * 3)
            os.utime(path, (1, 1))
        tile = self.copy_tile("tile.jpg", 1)
        self.assertEqual(thumb_cropper.prune_tile_copies(1), 0)
        self.assertTrue(all(path.exists() for path in kept) and os.path.exists(tile))

    def test_removed_copy_is_made_again(self) -> None:
        old = self.copy_tile("old.jpg", 9)
        for age in range(2):
            self.copy_tile(f"{age}.jpg", age)
        source = str(self.media / "old.jpg")
        self.assertTrue(thumb_cropper.has_prepared_temp_copy(source))
        self.assertEqual(thumb_cropper.prune_tile_copies(1), 1)
        self.assertFalse(thumb_cropper.has_prepared_temp_copy(source))
        self.assertTrue(thumb_cropper.has_prepared_temp_copy(str(self.media / "0.jpg")))
        self.assertEqual(thumb_cropper.temp_tile_copy(source), old)
        self.assertTrue(os.path.exists(old))

    def test_watching_again_renews_the_copy(self) -> None:
        for restart in (True, False):
            with self.subTest(restart=restart):
                again = self.copy_tile("again.jpg", 90)
                others = [self.copy_tile(f"{age}.jpg", age) for age in (1, 2)]
                if restart:
                    self.new_session()
                else:
                    thumb_cropper._cache_touch_at.clear()
                thumb_cropper.temp_tile_copy(str(self.media / "again.jpg"))
                with patch.object(thumb_cropper, "_log"):
                    self.assertEqual(thumb_cropper.prune_tile_copies(1), 1)
                self.assertEqual(
                    [os.path.exists(path) for path in (again, *others)], [True, True, False]
                )

    def test_copy_that_is_being_made_or_was_just_used_stays(self) -> None:
        busy = self.copy_tile("busy.jpg", 9)
        for age in range(2):
            self.copy_tile(f"{age}.jpg", age)
        lock = thumb_cropper._lock_for_temp_digest(Path(busy).stem)
        with lock:
            thumb_cropper.prune_tile_copies(1)
        self.assertTrue(os.path.exists(busy))

        self.assertFalse(thumb_cropper._remove_tile_copy(busy, os.stat(busy).st_mtime - 60))
        self.assertTrue(os.path.exists(busy))
        self.assertTrue(thumb_cropper._remove_tile_copy(busy, os.stat(busy).st_mtime))
        self.assertFalse(lock.locked())


class ServiceTests(unittest.TestCase):
    """The clean-up never runs on the threads that serve the preview."""

    def setUp(self) -> None:
        self.done = threading.Event()
        self.calls: list[tuple[int, str]] = []

        def prune(max_mb: int) -> int:
            self.calls.append((max_mb, threading.current_thread().name))
            self.done.set()
            return 0

        for target, value in (
            ("service.prune_tile_copies", prune),
            ("service.read_prefetch_settings", lambda: PrefetchSettings(tile_copy_max_mb=70)),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_in_the_background(self) -> None:
        service.TrickplayService.prune_tile_copies_in_background(MagicMock())
        self.assertTrue(self.done.wait(5))
        self.assertEqual(self.calls, [(70, "trickplay-tile-prune")])

    def test_after_a_video_and_at_the_start(self) -> None:
        stopped = MagicMock()
        service.TrickplayService.on_playback_stopped(stopped)
        names = [call[0] for call in stopped.method_calls]
        self.assertEqual(names, ["reset_playback_state", "prune_tile_copies_in_background"])

        running = MagicMock()
        running.monitor.abortRequested.return_value = True
        with patch.object(service, "ADDON", MagicMock()):
            service.TrickplayService.run(running)
        running.prune_tile_copies_in_background.assert_called_once_with()

    def test_default_limit(self) -> None:
        self.assertEqual(PrefetchSettings().tile_copy_max_mb, 300)


if __name__ == "__main__":
    unittest.main()
