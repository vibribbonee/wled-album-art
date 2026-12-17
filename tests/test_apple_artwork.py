"""Animated covers from Apple's public pages, with hand-made pages and playlists."""
from __future__ import annotations

import asyncio
import json
import random
from collections import OrderedDict
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from wled_album_art_under_test import apple_artwork, catalog_artwork
from wled_album_art_under_test.catalog_artwork import CatalogLookupError
from wled_album_art_under_test.online_artwork import OnlineArtworkLookup

PAGE = "https://music.apple.com/us/album/example/1"
MASTER = "https://mvod.itunes.apple.com/v/master.m3u8"
OWN_VIDEO = f'{{"videoArtwork":{{"motionDetailSquare":{{"video":"{MASTER}"}}}}}}'
PLAYLIST = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="hvc1.2",RESOLUTION=270x270
small-hevc.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3,CODECS="avc1.64",RESOLUTION=1080x1080
large.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.64",RESOLUTION=360x360
small.m3u8
"""
PIECES = "#EXTM3U\n#EXT-X-BYTERANGE:10@0\ncover.mp4\n#EXT-X-BYTERANGE:10@10\ncover.mp4\n"


class Response:
    def __init__(self, body, status=200, location=None):
        self.status = status
        self.body = body.encode() if isinstance(body, str) else body
        self.headers = {"Location": location} if location else {}
        self.content = SimpleNamespace(iter_chunked=self._chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def _chunks(self, _size):
        yield self.body

    def raise_for_status(self):
        assert self.status < 400


class Session:
    """Answers by address and remembers what was asked."""

    def __init__(self, answers, results):
        self.answers, self.results, self.calls = answers, results, []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if "/search" in url:
            return Response(json.dumps({"results": self.results}))
        answer = self.answers[url]
        return answer if isinstance(answer, Response) else Response(answer)


def hit(album="Example", artist="Band", track="Song"):
    return {"collectionName": album, "artistName": artist, "trackName": track, "collectionViewUrl": PAGE + "?uo=4"}


def answers(page=OWN_VIDEO):
    base = "https://mvod.itunes.apple.com/v/"
    return {PAGE: page, MASTER: PLAYLIST, base + "small.m3u8": PIECES, base + "cover.mp4": b"video"}


@pytest.fixture(autouse=True)
def apple(monkeypatch):
    monkeypatch.setattr(catalog_artwork, "_REQUEST_INTERVALS", {"deezer": 0, "theaudiodb": 0, "apple": 0})
    monkeypatch.setattr(catalog_artwork, "_PROVIDER_LOCKS", {"apple": asyncio.Lock()})
    monkeypatch.setattr(catalog_artwork, "_BACKOFF", OrderedDict())
    monkeypatch.setattr(apple_artwork.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    async def decode(_ffmpeg, video):
        assert video == b"video"
        return b"".join(bytes([i * 10, 0, 0]) * (apple_artwork.SIZE ** 2) for i in range(10))

    monkeypatch.setattr(apple_artwork.AppleArtworkLookup, "_async_decode", staticmethod(decode))


def lookup(session, **kwargs):
    found = OnlineArtworkLookup(session, animated_only=kwargs.pop("animated_only", True))
    found.configure("", "", providers=["apple"])
    return found


async def test_finds_the_video_and_returns_an_animation():
    session = Session(answers(), [hit("Example II"), hit("Example (Deluxe Edition)")])
    found = lookup(session)
    gif = await found.async_lookup("Song", "Band feat. Guest", "Example")
    with Image.open(BytesIO(gif)) as image:
        assert image.n_frames == 10 and image.size == (apple_artwork.SIZE,) * 2
    assert found.diagnostics()["matched_provider"] == "apple"
    assert session.calls[-2].endswith("/small.m3u8"), "the smallest avc1 version, not the smaller hvc1 one"
    before = len(session.calls)
    assert await found.async_lookup("Another song", "Band feat. Guest", "Example") == gif
    assert not [url for url in session.calls[before:] if "/search" not in url], "same album, no new download"


async def test_video_of_another_album_is_not_used():
    page = '{"videoArtwork":null,"more":' + OWN_VIDEO + "}"
    assert await lookup(Session(answers(page), [hit()])).async_lookup("Song", "Band", "Example") is None


@pytest.mark.parametrize("wrong", [hit("Example II"), hit(artist="Someone Else")])
async def test_wrong_album_or_artist_is_a_miss(wrong):
    session = Session(answers(), [wrong])
    assert await lookup(session).async_lookup("Song", "Band", "Example") is None
    assert all("/search" in url for url in session.calls)


async def test_without_album_the_song_decides():
    assert await lookup(Session(answers(), [hit(track="Other"), hit()])).async_lookup("Song", "Band") is not None


async def test_missing_plain_covers_are_not_searched_at_apple():
    session = Session(answers(), [hit()])
    assert await lookup(session, animated_only=False).async_lookup("Song", "Band", "Example") is None
    assert session.calls == []


async def test_other_hosts_are_refused():
    moved = answers() | {PAGE: Response("", 302, "https://example.com/elsewhere")}
    found = lookup(Session(moved, [hit()]))
    assert await found.async_lookup("Song", "Band", "Example") is None
    assert found.diagnostics()["provider_results"] == {"apple": "unsupported_image_host"}


@pytest.mark.parametrize("status,reason", [(403, "rate_limited"), (429, "rate_limited"), (503, "service_unavailable")])
async def test_apple_limits_start_a_cooldown(status, reason):
    session = Session({}, [])
    session.get = lambda url, **_kwargs: session.calls.append(url) or Response("", status)
    found = lookup(session)
    await found.async_lookup("Song", "Band", "Example")
    await found.async_lookup("Next", "Band", "Example")
    assert found.diagnostics()["provider_results"] == {"apple": reason}
    assert len(session.calls) == 1


async def test_without_ffmpeg_it_says_so(monkeypatch):
    monkeypatch.setattr(apple_artwork.shutil, "which", lambda _name: None)
    session = Session(answers(), [hit()])
    found = lookup(session)
    assert await found.async_lookup("Song", "Band", "Example") is None
    assert "ffmpeg" in found.failure_summary and session.calls == []


def _scene(value):
    return bytes((value * k) % 251 for k in range(1, 769))


def _jump(frames):
    return sum(abs(a - b) for a, b in zip(frames[-1], frames[0]))


def test_a_repeating_pattern_gives_exactly_one_loop():
    scenes = [_scene(i) for i in range(1, 31)]
    loop = apple_artwork.shorten([scenes[i % 30] for i in range(180)])
    assert len(loop) == 30 and len(set(loop)) == 30


def test_a_pattern_that_never_repeats_has_no_large_jump():
    def frame(i):
        return bytes(min(255, i + k % 7) for k in range(768))

    loop = apple_artwork.shorten([frame(i) for i in range(200)])
    assert 24 <= len(loop) <= 48
    assert _jump(loop) < 768 * 12, "the fade joins the end to the start"


def test_noise_is_not_rejected():
    rng = random.Random(1)
    assert 24 <= len(apple_artwork.shorten([rng.randbytes(768) for _ in range(90)])) <= 48
