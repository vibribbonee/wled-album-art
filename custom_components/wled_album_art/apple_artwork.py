"""Animated album covers from Apple Music's public album pages. No key or account.

This is not an official interface, so every surprise ends in "no animated cover".
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from collections import OrderedDict
from io import BytesIO
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image

from .catalog_artwork import (
    CatalogArtworkLookup, CatalogLookupError, artist_queries, match_key, same_title, title_queries,
)
from .const import USER_AGENT

_LOGGER = logging.getLogger(__name__)
SIZE = 128
FRAME_MS = 120
# The videos last 17 to 24 seconds. Keep a part of 3 to 6 seconds.
SHORTEST, LONGEST, BLEND = 24, 48, 6
_MAX_PAGE, _MAX_PLAYLIST, _MAX_VIDEO = 5_000_000, 500_000, 15_000_000
_DECODE_SECONDS = 30
_CACHE_SECONDS = 24 * 60 * 60
_MAX_CACHED = 32
_EDITION = re.compile(
    r"\s*-\s*(?:Single|EP)$|\s*[\[(][^\])]*(?:edition|version|deluxe|remaster)[^\])]*[\])]\s*$", re.I,
)


class AppleArtworkLookup:
    """Finds the video cover of an album and cuts a short loop out of it."""

    def __init__(self, session: aiohttp.ClientSession, catalog: CatalogArtworkLookup) -> None:
        self._session = session
        self._catalog = catalog
        # By album page, so the next song of an album needs no new download. None: it has no video.
        self._results: OrderedDict[str, tuple[float, bytes | None]] = OrderedDict()

    async def async_cover(self, title: str, artist: str, album: str) -> bytes | None:
        """A GIF, or None when Apple has no animated cover for this album."""
        ffmpeg = await asyncio.to_thread(shutil.which, "ffmpeg")
        if ffmpeg is None:
            raise CatalogLookupError("apple", "ffmpeg_missing")
        page = await self._async_album_page(title, artist, album)
        if page is None:
            return None
        cached = self._results.get(page)
        if cached and time.monotonic() < cached[0]:
            self._results.move_to_end(page)
            return cached[1]
        gif = await self._async_animation(page, ffmpeg)
        self._results[page] = time.monotonic() + _CACHE_SECONDS, gif
        self._results.move_to_end(page)
        while len(self._results) > _MAX_CACHED:
            self._results.popitem(last=False)
        return gif

    async def _async_album_page(self, title: str, artist: str, album: str) -> str | None:
        """The first hit is often another album, so compare the names."""
        words = album or title_queries(title)[-1]
        for credit in artist_queries(artist):
            found = await self._catalog.async_json("apple", "https://itunes.apple.com/search", {
                "media": "music", "entity": "album" if album else "song", "limit": 10, "term": f"{credit} {words}",
            })
            results = found.get("results")
            for result in results if isinstance(results, list) else []:
                if not isinstance(result, dict):
                    continue
                name = str(result.get("collectionName" if album else "trackName") or "")
                right = same_album(name, album) if album else same_title(name, title)
                credits = {match_key(value) for value in artist_queries(str(result.get("artistName") or ""))}
                url = str(result.get("collectionViewUrl") or "").split("?")[0]
                if right and match_key(credit) in credits and url:
                    return url
        return None

    async def _async_animation(self, page: str, ffmpeg: str) -> bytes | None:
        playlist = playlist_in((await self._async_get(page, _MAX_PAGE)).decode("utf-8", "replace"))
        if playlist is None:
            return None
        media = smallest_version(playlist, (await self._async_get(playlist, _MAX_PLAYLIST)).decode("utf-8", "replace"))
        video = media and only_file(media, (await self._async_get(media, _MAX_PLAYLIST)).decode("utf-8", "replace"))
        if not video:
            return None
        raw = await self._async_decode(ffmpeg, await self._async_get(video, _MAX_VIDEO))
        return await asyncio.to_thread(loop_gif, raw)

    async def _async_get(self, url: str, limit: int) -> bytes:
        for _ in range(4):
            parts = urlsplit(url)
            if parts.scheme != "https" or not is_trusted_host(parts.hostname or "") or parts.port not in {None, 443}:
                raise CatalogLookupError("apple", "unsupported_image_host")
            async with self._session.get(
                url, headers={"User-Agent": USER_AGENT}, timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False,
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data += chunk
                    if len(data) > limit:
                        raise CatalogLookupError("apple", "image_download_failed")
                return bytes(data)
        raise CatalogLookupError("apple", "image_download_failed")

    @staticmethod
    async def _async_decode(ffmpeg: str, video: bytes) -> bytes:
        """Read from start to end: seeking in these fragmented files can return the first frame every time."""
        process = await asyncio.create_subprocess_exec(
            ffmpeg, "-v", "error", "-t", str(_DECODE_SECONDS), "-i", "pipe:0", "-an",
            "-vf", f"fps={1000 / FRAME_MS},scale={SIZE}:{SIZE}:flags=area",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw, problem = await process.communicate(video)
        finally:
            if process.returncode is None:  # out of time, or no longer needed
                process.kill()
                await process.wait()
        if process.returncode or not raw:
            _LOGGER.debug("ffmpeg could not read the cover: %s", problem[-200:])
            raise CatalogLookupError("apple", "image_download_failed")
        return raw


def is_trusted_host(host: str) -> bool:
    host = host.casefold().rstrip(".")
    return host in {"music.apple.com", "itunes.apple.com"} or host.endswith(".itunes.apple.com")


def same_album(actual: str, expected: str) -> bool:
    """"Example (Deluxe Edition)" is "Example", but "Example II" is not."""
    def names(value: str) -> set[str]:
        return {match_key(value), match_key(_EDITION.sub("", value))} - {""}

    return bool(names(actual) & names(expected))


def playlist_in(page: str) -> str | None:
    """Only the first videoArtwork is about this album; later ones belong to other albums."""
    own = page.partition('"videoArtwork":')[2][:4000]
    if not own.startswith("{"):
        return None
    found = re.search(r'"video":"(https://[^"\\]+\.m3u8)"', own.partition('"motionDetailSquare":')[2])
    return found[1] if found else None


def smallest_version(address: str, playlist: str) -> str | None:
    """The smallest H.264 version that is not smaller than the frames."""
    lines = playlist.splitlines()
    versions = []
    for line, following in zip(lines, lines[1:]):
        size = re.search(r"RESOLUTION=(\d+)x", line)
        if line.startswith("#EXT-X-STREAM-INF") and "avc1" in line and size and int(size[1]) >= SIZE:
            versions.append((int(size[1]), following.strip()))
    return urljoin(address, min(versions)[1]) if versions else None


def only_file(address: str, playlist: str) -> str | None:
    """The pieces are ranges of one MP4, so that file is the whole video."""
    files = {line.strip() for line in playlist.splitlines() if line.strip() and not line.startswith("#")}
    return urljoin(address, files.pop()) if len(files) == 1 else None


def loop_gif(raw: bytes) -> bytes | None:
    """Slow; call it in a thread."""
    length = SIZE * SIZE * 3
    frames = [raw[at:at + length] for at in range(0, len(raw) - length + 1, length)]
    if len(set(frames)) < 2:
        return None
    images = [
        Image.frombytes("RGB", (SIZE, SIZE), frame).quantize(256, dither=Image.Dither.NONE)
        for frame in shorten(frames)
    ]
    out = BytesIO()
    images[0].save(
        out, "GIF", save_all=True, append_images=images[1:], duration=FRAME_MS, loop=0, disposal=1, optimize=False,
    )
    return out.getvalue()


def shorten(frames: list[bytes]) -> list[bytes]:
    """Cutting the video off gives a visible jump, so look for a part that joins up."""
    n = len(frames)
    if n <= LONGEST:
        return frames
    step = max(1, len(frames[0]) // 260)
    if step % 3 == 0:
        step += 1  # otherwise only one colour would be compared
    small = [frame[::step] for frame in frames]

    def difference(one: int, other: int) -> int:
        return sum(abs(a - b) for a, b in zip(small[one % n], small[other % n]))

    moves = [difference(i, i + 1) for i in range(n)]
    total = sum(moves)
    usual = max(1, sorted(moves)[n // 2])
    moved = [0]  # up to and including each frame, for two rounds
    for i in range(2 * n):
        moved.append(moved[-1] + moves[i % n])
    whole = moves[-1] <= usual * 2  # the video itself joins up, so a part may run past its end
    best, lowest = (min(BLEND, n - LONGEST), LONGEST), float("inf")
    for length in range(SHORTEST, LONGEST + 1):
        for start in range(n) if whole else range(BLEND, n - length - 1):
            if (moved[start + length] - moved[start]) * n < total * length / 2:
                continue  # hardly moves: it joins up well, but it is dull
            # Two frames in a row, so the movement also carries on in the same direction.
            jump = (difference(start, start + length) + difference(start + 1, start + length + 1)) / 2
            score = jump * (1 + 0.3 * (LONGEST - length) / (LONGEST - SHORTEST + 1))
            if score < lowest:
                lowest, best = score, (start, length)
    start, length = best
    result = [frames[(start + i) % n] for i in range(length)]
    if difference(start, start + length) > usual * 1.5:  # still a jump: fade into what comes before the start
        shape = (len(frames[0]) // 3, 1)
        for k in range(BLEND):
            at = length - BLEND + k
            before = frames[(start - BLEND + k) % n]
            result[at] = Image.blend(
                Image.frombytes("RGB", shape, result[at]), Image.frombytes("RGB", shape, before), (k + 1) / (BLEND + 1),
            ).tobytes()
    return result
