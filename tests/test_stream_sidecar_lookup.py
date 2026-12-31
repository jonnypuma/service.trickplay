"""Chapter files are looked for beside files, never beside a stream address."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from tests.kodi_test_stubs import install_kodi_stubs

install_kodi_stubs()

import skippy_chapters  # noqa: E402

STREAMS = (
    "http://server:8096/Videos/0123/stream?static=true&MediaSourceId=0123&ApiKey=x",
    "https://server/videos/0123/master.m3u8?MediaSourceId=0123",
    "HTTP://server/film.mkv",
    "plugin://plugin.video.jellyfin/?mode=play&id=0123",
)


class StreamSidecarLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        skippy_chapters.invalidate_skippy_chapter_cache()
        self.addCleanup(skippy_chapters.invalidate_skippy_chapter_cache)

    def test_a_stream_address_is_never_read(self) -> None:
        for address in STREAMS:
            vfs = MagicMock()
            with self.subTest(address=address), patch.object(skippy_chapters, "xbmcvfs", vfs):
                self.assertEqual(skippy_chapters._sidecar_spans_for_media(address), ())
                self.assertEqual(vfs.mock_calls, [])

    def test_the_seek_label_of_a_stream_reads_nothing(self) -> None:
        vfs = MagicMock()
        with patch.object(skippy_chapters, "xbmcvfs", vfs), patch.object(
            skippy_chapters.xbmc, "getInfoLabel", return_value=""
        ), patch.object(skippy_chapters, "_skippy_snapshot_spans", return_value=()):
            self.assertEqual(
                skippy_chapters.resolve_chapter_or_skippy_label(60, STREAMS[0]), ""
            )
        self.assertEqual(vfs.mock_calls, [])

    def test_files_on_a_share_are_still_looked_up(self) -> None:
        edl = "nfs://nas/films/Film.edl"
        with patch.object(
            skippy_chapters,
            "_read_text_file",
            side_effect=lambda path: "10 20 3" if path == edl else "",
        ):
            spans = skippy_chapters._sidecar_spans_for_media("nfs://nas/films/Film.mkv")
        self.assertEqual([(s.start_seconds, s.label) for s in spans], [(10.0, "Commercial")])


if __name__ == "__main__":
    unittest.main()
