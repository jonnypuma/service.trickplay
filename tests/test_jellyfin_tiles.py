"""Trickplay tiles from a Jellyfin server (GitHub issue 1), against a small fake server."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "tests")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from kodi_test_stubs import install_kodi_stubs  # noqa: E402

install_kodi_stubs()

import jellyfin_tiles  # noqa: E402
import thumb_cropper  # noqa: E402
import trickplay_resolver  # noqa: E402
from generator_settings import JellyfinSettings  # noqa: E402
from vfs_paths import redact_addresses  # noqa: E402

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

ITEM = "0123456789abcdef0123456789abcdef"
VERSION = "fedcba9876543210fedcba9876543210"
USER_TOKEN = "usertoken111"
API_KEY = "adminkey222"
INFO = {
    "Width": 320,
    "Height": 180,
    "TileWidth": 10,
    "TileHeight": 10,
    "ThumbnailCount": 725,
    "Interval": 10000,
    "Bandwidth": 1234,
}


def tile_picture(index: int) -> bytes:
    """Ten by ten cells of 32x18, each in a colour of its own."""
    image = Image.new("RGB", (320, 180))
    for cell in range(100):
        colour = (cell * 2, index * 30, 128)
        image.paste(colour, (cell % 10 * 32, cell // 10 * 18, cell % 10 * 32 + 32, cell // 10 * 18 + 18))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


class FakeJellyfin:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.versions = {ITEM: {"320": INFO}}
        self.tile = b"\xff\xd8 picture"
        self.redirect_to = ""
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append((self.path, self.headers.get("Authorization") or ""))
                status, body, extra = outer.answer(self.path, self.headers)
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def answer(self, path: str, headers) -> tuple[int, bytes, dict]:
        if headers.get("Authorization") not in (
            f'MediaBrowser Token="{USER_TOKEN}"',
            f'MediaBrowser Token="{API_KEY}"',
        ):
            return 401, b"", {}
        split = urlsplit(path)
        parts = split.path.replace("/jellyfin", "", 1).split("/")
        if self.redirect_to:
            return 302, b"", {"Location": self.redirect_to + path}
        if parts[1] == "Items":
            asked = parse_qs(split.query)
            if asked.get("fields") != ["Trickplay"] or asked.get("ids") != [ITEM]:
                return 200, b'{"Items": []}', {}
            body = {"Items": [{"Id": ITEM, "Trickplay": self.versions}]}
            return 200, json.dumps(body).encode(), {}
        if parts[1] == "Videos" and parts[3] == "Trickplay" and parts[2] in self.versions:
            body = self.tile(int(parts[5].split(".")[0])) if callable(self.tile) else self.tile
            return 200, body, {}
        return 404, b"", {}

    def stream(self, token: str = USER_TOKEN, version: str = ITEM) -> str:
        """The address jellyfin-kodi builds (playutils.direct_url)."""
        address = f"{self.url}/Videos/{ITEM}/stream?static=true&MediaSourceId={version}"
        return f"{address}&ApiKey={token}" if token else address


class ServerTestCase(unittest.TestCase):
    settings = JellyfinSettings()

    def setUp(self) -> None:
        self.server = FakeJellyfin()
        self.addCleanup(self.server.close)
        self.log: list[str] = []
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = JellyfinSettings()
        for target, value in (
            ("jellyfin_tiles.xbmc.log", lambda text, level=0: self.log.append(text)),
            ("trickplay_resolver.xbmc.log", lambda text, level=0: self.log.append(text)),
            ("thumb_cropper.xbmc.log", lambda text, level=0: self.log.append(text)),
            ("generator_settings.read_jellyfin_settings", lambda: self.settings),
            ("thumb_cropper.TEMP_DIR", self.temp.name),
            ("thumb_cropper._ensure_dir", lambda path: None),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        jellyfin_tiles._tokens.clear()
        jellyfin_tiles._failed_until.clear()
        thumb_cropper._prepared_temp_tiles.clear()

    def load(self, address: str, **options):
        return trickplay_resolver.load_trickplay_for_file(
            address,
            preferred_width=options.pop("width", 320),
            interval_ms=10000,
            duration_seconds=7250,
            debug=True,
            **options,
        )

    def assert_no_secrets(self) -> None:
        for secret in (USER_TOKEN, API_KEY):
            self.assertNotIn(secret, "\n".join(self.log))


class StreamAddressTests(unittest.TestCase):
    def test_addresses_from_jellyfin(self) -> None:
        dashed = "01234567-89ab-cdef-0123-456789abcdef"
        for address, server, source, token in (
            (f"http://nas:8096/Videos/{ITEM}/stream?static=true&MediaSourceId={VERSION}&ApiKey=t", "http://nas:8096", VERSION, "t"),
            (f"https://Example.org/jellyfin/Videos/{ITEM}/stream.mkv?api_key=t", "https://example.org/jellyfin", ITEM, "t"),
            (f"http://nas:8096/videos/{dashed}/master.m3u8?DeviceId=x&MediaSourceId={VERSION}&ApiKey=t&maxWidth=1920", "http://nas:8096", VERSION, "t"),
            (f"http://me:secret@nas/Videos/{ITEM}/stream|User-Agent=Kodi", "http://nas", ITEM, ""),
        ):
            with self.subTest(address):
                stream = jellyfin_tiles.parse_stream_url(address)
                self.assertEqual(
                    (stream.server, stream.item_id, stream.source_id, stream.token),
                    (server, ITEM, source, token),
                )

    def test_other_addresses_are_left_alone(self) -> None:
        for address in (
            "",
            "nfs://nas/Films/Film.mkv",
            "plugin://plugin.video.jellyfin/?id=1",
            "http://iptv.example/live/user/pass/123.ts",
            "http://emby:8096/Videos/4711/stream?api_key=t",
            f"http://nas:8096/Audio/{ITEM}/stream.flac?ApiKey=t",
            f"http://nas:8096/Videos/{ITEM}/live.m3u8?ApiKey=t",
            "http://[broken/Videos",
        ):
            with self.subTest(address):
                self.assertIsNone(jellyfin_tiles.parse_stream_url(address))


class LogTests(unittest.TestCase):
    def test_addresses_in_the_log_hold_no_secrets(self) -> None:
        tile = f"http://nas:8096/Videos/{ITEM}/Trickplay/320/3.jpg"
        for message, expected in (
            (f"Playback started: http://nas:8096/Videos/{ITEM}/stream?ApiKey=abc", "Playback started: http://nas:8096/..."),
            ("Load failed for 'https://tv.example/live/user/pass/1.ts': timeout", "Load failed for 'https://tv.example/...': timeout"),
            ("Playback started: http://me:pw@nas/Film.mkv|Authorization=Basic%20abc", "Playback started: http://nas/..."),
            ("Playback started: smb://me:pw@nas/Films/A film @ home.mkv", "Playback started: smb://nas/Films/A film @ home.mkv"),
            ("Playback started: nfs://nas/Films/A film.mkv", "Playback started: nfs://nas/Films/A film.mkv"),
            (f"Could not load tile {tile}?tag=0a: 404", f"Could not load tile {tile} 404"),
            ("Skin profile: Aeon", "Skin profile: Aeon"),
        ):
            with self.subTest(message):
                self.assertEqual(redact_addresses(message), expected)


class LoadTests(ServerTestCase):
    def test_tiles_with_the_token_of_the_stream(self) -> None:
        resolution = self.load(self.server.stream())
        self.assertTrue(resolution.is_usable)
        self.assertEqual(
            (resolution.thumb_width, resolution.thumb_height, resolution.thumbnail_count),
            (320, 180, 725),
        )
        self.assertEqual(len(resolution.tile_paths), 8)
        lookup = trickplay_resolver.lookup_thumbnail(resolution, 5005, resolution.interval_ms)
        self.assertEqual((lookup.tile_path, lookup.col, lookup.row), (resolution.tile_paths[5], 0, 0))
        local = thumb_cropper.temp_tile_copy(lookup.tile_path)
        self.assertEqual(Path(local).read_bytes(), self.server.tile)
        self.assertNotIn(USER_TOKEN, " ".join(resolution.tile_paths))
        self.assertTrue(all(USER_TOKEN not in path for path, _ in self.server.requests))
        self.assert_no_secrets()

    def test_a_tile_is_fetched_once(self) -> None:
        tile = self.load(self.server.stream()).tile_paths[0]
        for _ in range(3):
            thumb_cropper.temp_tile_copy(tile)
        self.assertEqual(sum("/Trickplay/" in path for path, _ in self.server.requests), 1)

    def test_other_version_of_a_film(self) -> None:
        self.server.versions = {ITEM: {"320": INFO}, VERSION: {"320": {**INFO, "ThumbnailCount": 90}}}
        resolution = self.load(self.server.stream(version=VERSION))
        self.assertEqual(resolution.thumbnail_count, 90)
        self.assertIn(f"/Videos/{VERSION}/Trickplay/320/0.jpg", resolution.tile_paths[0])
        self.server.versions = {ITEM: {"320": INFO}}
        self.assertIsNone(self.load(self.server.stream(version=VERSION)))

    def test_preferred_width(self) -> None:
        self.server.versions = {ITEM: {"320": INFO, "640": {**INFO, "Width": 640, "Height": 360}}}
        self.assertEqual(self.load(self.server.stream(), width=640).thumb_width, 640)
        self.assertEqual(self.load(self.server.stream(), width=320).thumb_width, 320)

    def test_new_tiles_get_new_addresses(self) -> None:
        before = self.load(self.server.stream()).tile_paths[0]
        self.server.versions = {ITEM: {"320": {**INFO, "Bandwidth": 999}}}
        self.assertNotEqual(self.load(self.server.stream()).tile_paths[0], before)

    def test_server_behind_a_base_path(self) -> None:
        address = self.server.stream().replace("/Videos/", "/jellyfin/Videos/")
        resolution = self.load(address)
        self.assertIsNotNone(thumb_cropper.temp_tile_copy(resolution.tile_paths[0]))
        self.assertTrue(all(path.startswith("/jellyfin/") for path, _ in self.server.requests))

    def test_no_tiles_or_unusable_answer(self) -> None:
        for versions in (
            {},
            {ITEM: {}},
            {ITEM: {"320": {**INFO, "TileWidth": 0}}},
            {ITEM: {"320": {**INFO, "ThumbnailCount": 10**12}}},
            {ITEM: {"320": {"Width": 320}}},
            {ITEM: {"wide": INFO}},
            {ITEM: "nonsense"},
        ):
            with self.subTest(versions):
                self.server.versions = versions
                self.assertIsNone(self.load(self.server.stream()))

    def test_switched_off(self) -> None:
        self.settings = JellyfinSettings(enabled=False)
        self.assertIsNone(self.load(self.server.stream()))
        self.assertEqual(self.server.requests, [])


class SignInTests(ServerTestCase):
    def test_own_key_for_a_stream_without_token(self) -> None:
        for own in (self.server.url, self.server.url + "/", self.server.url.replace("http://", "")):
            with self.subTest(own):
                self.settings = JellyfinSettings(server=own, api_key=API_KEY)
                resolution = self.load(self.server.stream(token=""))
                self.assertIsNotNone(thumb_cropper.temp_tile_copy(resolution.tile_paths[0]))
        self.assert_no_secrets()

    def test_own_key_goes_to_no_other_server(self) -> None:
        for own in ("http://192.0.2.1:8096", self.server.url.replace("http:", "https:"), self.server.url + "/other", ""):
            with self.subTest(own):
                self.settings = JellyfinSettings(server=own, api_key=API_KEY)
                self.assertIsNone(self.load(self.server.stream(token="")))
        self.assertEqual(self.server.requests, [])

    def test_token_of_the_stream_comes_first(self) -> None:
        self.settings = JellyfinSettings(server=self.server.url, api_key=API_KEY)
        self.load(self.server.stream())
        self.assertIn(USER_TOKEN, self.server.requests[0][1])

    def test_refused_sign_in(self) -> None:
        self.assertIsNone(self.load(self.server.stream(token="expired333")))
        self.assertIn("sign-in refused", "\n".join(self.log))
        self.assertNotIn("expired333", "\n".join(self.log))

    def test_token_does_not_follow_a_redirect_to_another_server(self) -> None:
        other = FakeJellyfin()
        self.addCleanup(other.close)
        self.server.redirect_to = other.url.replace("127.0.0.1", "localhost")
        self.assertIsNone(self.load(self.server.stream()))
        self.assertEqual(other.requests, [])

    def test_settings_do_not_show_the_key(self) -> None:
        self.assertNotIn(API_KEY, repr(JellyfinSettings(api_key=API_KEY)))


class FailureTests(ServerTestCase):
    def test_failed_tile_is_not_asked_for_on_every_step(self) -> None:
        tile = self.load(self.server.stream()).tile_paths[0]
        self.server.tile = b"<html>error</html>"
        with patch("jellyfin_tiles.time.monotonic", return_value=1000.0):
            for _ in range(5):
                self.assertIsNone(thumb_cropper.temp_tile_copy(tile))
        self.assertEqual(sum("/Trickplay/" in path for path, _ in self.server.requests), 1)
        self.assertEqual(os.listdir(self.temp.name), [])
        self.server.tile = b"\xff\xd8 picture"
        with patch("jellyfin_tiles.time.monotonic", return_value=1010.0):
            self.assertIsNotNone(thumb_cropper.temp_tile_copy(tile))

    def test_server_gone(self) -> None:
        address = self.server.stream()
        self.server.close()
        with patch("jellyfin_tiles.REQUEST_TIMEOUT_SEC", 1):
            self.assertIsNone(self.load(address))
        self.assert_no_secrets()


@unittest.skipIf(Image is None, "Pillow is not installed")
class PictureTests(ServerTestCase):
    def test_right_cell_of_the_right_tile(self) -> None:
        self.server.tile = tile_picture
        self.server.versions = {ITEM: {"32": {**INFO, "Width": 32, "Height": 18}}}
        resolution = self.load(self.server.stream(), width=32)
        lookup = trickplay_resolver.lookup_thumbnail(resolution, 2375, resolution.interval_ms)
        self.assertEqual((lookup.col, lookup.row), (7, 3))
        out = os.path.join(self.temp.name, "crop.jpg")
        self.assertTrue(
            thumb_cropper._crop_with_pillow(
                lookup.tile_path, lookup.col, lookup.row, lookup.thumb_width, lookup.thumb_height, out
            )
        )
        with Image.open(out) as crop:
            self.assertEqual(crop.size, (32, 18))
            red, green, blue = crop.convert("RGB").getpixel((16, 9))
        self.assertLess(abs(red - 74) + abs(green - 60) + abs(blue - 128), 12)


if __name__ == "__main__":
    unittest.main()
