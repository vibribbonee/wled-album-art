"""Artwork the user pinned to an album or a track.

Cover services only return an album's main image. When a better one exists
somewhere else (an animated upload on Last.fm, a fan scan, a local file served
by Home Assistant), the user pins its URL and every player showing that album
or track uses it ahead of its own cover. The player's cover stays the fallback
if the pinned image cannot be loaded.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .settings import normalize_input_name

DATA_KEY = f"{DOMAIN}_artwork_pins"
SCOPES = ("album", "track")


def track_identity(attributes) -> tuple[str, str, str]:
    """(artist, album, title) as a player reports them."""
    attributes = attributes or {}
    artist = str(attributes.get("media_album_artist") or attributes.get("media_artist") or "")
    return artist, str(attributes.get("media_album_name") or ""), str(attributes.get("media_title") or "")


def pin_key(scope: str, artist: str, name: str) -> str | None:
    """Stable key; punctuation and case do not matter ("Get Up" == "get-up")."""
    artist_key, name_key = normalize_input_name(artist), normalize_input_name(name)
    if scope not in SCOPES or not artist_key or not name_key:
        return None
    return f"{scope}:{artist_key}|{name_key}"


def _words(value) -> str:
    """Lower-case words with punctuation removed ("'Get Up'" -> "get up")."""
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def valid_image_url(url: str) -> bool:
    """Absolute http(s) URLs, or a path on this Home Assistant (e.g. /local/...)."""
    url = str(url or "").strip()
    if url.startswith("/") and not url.startswith("//"):
        return True
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class ArtworkPins:
    """Pins shared by every Music Artwork Lighting entry, kept across restarts."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, DATA_KEY)
        self._pins: dict[str, dict] = {}
        self._listeners: set = set()

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        pins = stored.get("pins") if isinstance(stored, dict) else None
        self._pins = {
            key: value for key, value in (pins or {}).items()
            if isinstance(value, dict) and valid_image_url(value.get("url", ""))
        }

    def add_listener(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def url_for(self, attributes) -> str | None:
        """A track pin wins over an album pin."""
        artist, album, title = track_identity(attributes)
        for scope, name in (("track", title), ("album", album)):
            key = pin_key(scope, artist, name)
            if key and key in self._pins:
                return self._pins[key]["url"]
        return None

    def has_album_pins_for(self, artist: str) -> bool:
        artist_key = normalize_input_name(artist)
        return bool(artist_key) and any(
            key.startswith(f"album:{artist_key}|") for key in self._pins
        )

    def album_url(self, artist: str, album: str) -> str | None:
        """URL of the artist's pinned album that ``album`` names.

        Catalogs decorate album titles ("NewJeans 2nd EP 'Get Up'"), so a pin
        also matches when its name appears as whole words inside ``album``.
        """
        key = pin_key("album", artist, album)
        if key and key in self._pins:
            return self._pins[key]["url"]
        artist_key = normalize_input_name(artist)
        found = f" {_words(album)} "
        for pin_key_, pin in self._pins.items():
            if (
                pin_key_.startswith(f"album:{artist_key}|")
                and (name := _words(pin.get("name", "")))
                and f" {name} " in found
            ):
                return pin["url"]
        return None

    def pins(self) -> list[dict]:
        return [dict(value, key=key) for key, value in sorted(self._pins.items())]

    async def async_pin(self, url: str, scope: str, artist: str, name: str) -> str:
        key = pin_key(scope, artist, name)
        if key is None:
            raise ValueError("Pinning needs an artist and an album or track name")
        self._pins[key] = {
            "url": str(url).strip(), "scope": scope, "artist": artist, "name": name,
            "pinned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        await self._async_save()
        return key

    async def async_unpin(self, scope: str, artist: str, name: str) -> bool:
        key = pin_key(scope, artist, name)
        if key is None or self._pins.pop(key, None) is None:
            return False
        await self._async_save()
        return True

    async def _async_save(self) -> None:
        await self._store.async_save({"pins": self._pins})
        for listener in list(self._listeners):
            listener()


async def async_get_pins(hass: HomeAssistant) -> ArtworkPins:
    """The one shared ArtworkPins, loaded on first use."""
    async with hass.data.setdefault(f"{DATA_KEY}_lock", asyncio.Lock()):
        pins = hass.data.get(DATA_KEY)
        if pins is None:
            pins = ArtworkPins(hass)
            await pins.async_load()
            hass.data[DATA_KEY] = pins
        return pins
