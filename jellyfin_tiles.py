"""Trickplay tiles straight from a Jellyfin server, for videos it streams.

jellyfin-kodi (Add-on Mode) plays an address that names the server, the video and
the user's access token:

    https://server/Videos/<item>/stream?static=true&MediaSourceId=<version>&ApiKey=<token>

The server lists its trickplay sets under /Items and serves the sprite tiles under
/Videos/<version>/Trickplay/<width>/<index>.jpg.

The token only ever travels in a request header. Tile addresses carry none, as they
end up in cache keys and in the log.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

import xbmc

from vfs_paths import redact_addresses

REQUEST_TIMEOUT_SEC = 15
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_TILE_BYTES = 40 * 1024 * 1024
MAX_GRID = 50
MAX_THUMBNAILS = 200_000
# A tile that failed is asked for again on every scrub step; hold that back.
RETRY_SEC = 5.0
RETRY_REFUSED_SEC = 300.0

_GUID = r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_GUID_RE = re.compile(rf"^(?:{_GUID})$", re.IGNORECASE)
_STREAM_PATH_RE = re.compile(
    rf"^(?P<base>.*)/videos/(?P<item>{_GUID})"
    r"/(?:stream(?:\.[a-z0-9]+)?|master\.m3u8|main\.m3u8)$",
    re.IGNORECASE,
)
_TILE_URL_RE = re.compile(
    r"^(?P<server>https?://[^?#]+)/Videos/[0-9a-f]{32}/Trickplay/\d+/\d+\.jpg\?tag=[0-9a-f]+$"
)

_lock = threading.Lock()
_tokens: dict[str, str] = {}
_failed_until: dict[str, float] = {}


@dataclass(frozen=True)
class JellyfinStream:
    server: str  # scheme://host[:port][/base], no trailing slash
    item_id: str
    source_id: str
    token: str = ""


@dataclass(frozen=True)
class JellyfinTileSet:
    width: int
    height: int
    columns: int
    rows: int
    interval_ms: int
    thumbnail_count: int
    tile_urls: tuple[str, ...]


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"[service.trickplay] {redact_addresses(message)}", level)


def _plain_id(value: str) -> str:
    return value.replace("-", "").lower() if _GUID_RE.match(value or "") else ""


def _netloc(split) -> str:
    """Host and port without any user:password@."""
    return split.netloc.rpartition("@")[2].lower()


def parse_stream_url(url: str) -> JellyfinStream | None:
    """Recognise the address of a video stream from a Jellyfin server."""
    address = (url or "").partition("|")[0].strip()
    try:
        split = urlsplit(address)
    except ValueError:
        return None
    if split.scheme.lower() not in ("http", "https") or not _netloc(split):
        return None
    match = _STREAM_PATH_RE.match(split.path)
    if match is None:
        return None
    query = {key.lower(): value for key, value in parse_qsl(split.query)}
    item_id = _plain_id(match.group("item"))
    return JellyfinStream(
        server=f"{split.scheme.lower()}://{_netloc(split)}{match.group('base').rstrip('/')}",
        item_id=item_id,
        source_id=_plain_id(query.get("mediasourceid", "")) or item_id,
        token=query.get("apikey") or query.get("api_key") or "",
    )


def _origin(address: str) -> tuple[str, str, int, str] | None:
    address = (address or "").strip()
    if not address:
        return None
    if "://" not in address:
        address = f"http://{address}"
    try:
        split = urlsplit(address)
        scheme = split.scheme.lower()
        port = split.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if scheme not in ("http", "https") or not split.hostname:
        return None
    return scheme, split.hostname.lower(), port, split.path.rstrip("/").lower()


def token_for_stream(stream: JellyfinStream, own_server: str, own_key: str) -> str:
    """The stream's own token, else the user's key, but only for the user's server."""
    if stream.token:
        return stream.token
    if own_key and _origin(own_server) == _origin(stream.server):
        return own_key.strip()
    return ""


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """urllib repeats the headers after a redirect; keep the token on its server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if old.hostname != new.hostname or (
            old.scheme == "https" and new.scheme != "https"
        ):
            raise urllib.error.HTTPError(
                req.full_url, code, "redirect to another server refused", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SameHostRedirects)


def _get(url: str, token: str, max_bytes: int) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f'MediaBrowser Token="{token}"',
            "User-Agent": "service.trickplay",
        },
    )
    with _opener.open(request, timeout=REQUEST_TIMEOUT_SEC) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("answer is too large")
    return data


def _tile_set(stream: JellyfinStream, width_key: str, info: dict) -> JellyfinTileSet | None:
    try:
        folder_width = int(width_key)
        width = int(info.get("Width") or folder_width)
        height = int(info.get("Height") or 0)
        columns, rows = int(info["TileWidth"]), int(info["TileHeight"])
        interval_ms, count = int(info["Interval"]), int(info["ThumbnailCount"])
        bandwidth = int(info.get("Bandwidth") or 0)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not (
        folder_width > 0
        and width > 0
        and height >= 0
        and 1 <= columns <= MAX_GRID
        and 1 <= rows <= MAX_GRID
        and interval_ms > 0
        and 0 < count <= MAX_THUMBNAILS
    ):
        return None
    # Changes when the server makes new tiles, so that old cached ones are left alone.
    tag = zlib.crc32(
        f"{width}x{height} {columns}x{rows} {interval_ms} {count} {bandwidth}".encode()
    )
    tiles = -(-count // (columns * rows))
    base = f"{stream.server}/Videos/{stream.source_id}/Trickplay/{folder_width}"
    return JellyfinTileSet(
        width=width,
        height=height,
        columns=columns,
        rows=rows,
        interval_ms=interval_ms,
        thumbnail_count=count,
        tile_urls=tuple(f"{base}/{index}.jpg?tag={tag:08x}" for index in range(tiles)),
    )


def fetch_tile_sets(stream: JellyfinStream, token: str) -> list[JellyfinTileSet]:
    """Ask the server which trickplay sets it has for the version that is playing."""
    try:
        raw = _get(
            f"{stream.server}/Items?ids={stream.item_id}&fields=Trickplay",
            token,
            MAX_MANIFEST_BYTES,
        )
        items = json.loads(raw.decode("utf-8"))["Items"]
        versions = (items[0].get("Trickplay") or {}) if items else {}
        sets = next(
            (value for key, value in versions.items() if _plain_id(key) == stream.source_id),
            {},
        )
        found = [_tile_set(stream, key, info) for key, info in sets.items()]
    except urllib.error.HTTPError as exc:
        hint = " (sign-in refused)" if exc.code in (401, 403) else ""
        _log(f"Jellyfin answered {exc.code}{hint}: {exc.reason}", xbmc.LOGWARNING)
        return []
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        _log(f"Could not read the trickplay list from Jellyfin: {exc}", xbmc.LOGWARNING)
        return []
    usable = [entry for entry in found if entry is not None]
    if not usable:
        _log("Jellyfin has no trickplay images for this video")
        return []
    with _lock:
        _tokens[stream.server] = token
        _failed_until.clear()
    return usable


def is_tile_url(path: str) -> bool:
    return bool(path) and _TILE_URL_RE.match(path) is not None


def download_tile(url: str, target_path: str) -> bool:
    """Save one sprite tile; True when target_path holds the complete picture."""
    match = _TILE_URL_RE.match(url or "")
    if match is None:
        return False
    with _lock:
        token = _tokens.get(match.group("server"), "")
        if not token or time.monotonic() < _failed_until.get(url, 0.0):
            return False
    part_path = f"{target_path}.part"
    wait = RETRY_SEC
    try:
        data = _get(url, token, MAX_TILE_BYTES)
        if not data.startswith(b"\xff\xd8"):
            raise ValueError("not a JPEG picture")
        with open(part_path, "wb") as handle:
            handle.write(data)
        os.replace(part_path, target_path)
        return True
    except urllib.error.HTTPError as exc:
        reason = f"{exc.code} {exc.reason}"
        if exc.code in (401, 403, 404):
            wait = RETRY_REFUSED_SEC
    except (OSError, ValueError) as exc:
        reason = str(exc)
    try:
        os.remove(part_path)
    except OSError:
        pass
    with _lock:
        _failed_until[url] = time.monotonic() + wait
    _log(f"Could not load tile {url}: {reason}", xbmc.LOGWARNING)
    return False
