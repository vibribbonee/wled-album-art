"""Services for pinning artwork to an album or track."""
from __future__ import annotations

import asyncio

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .artwork_fetcher import ArtworkFetcher
from .artwork_pins import SCOPES, async_get_pins, track_identity, valid_image_url
from .const import DOMAIN
from .error_utils import safe_error_text

SERVICE_PIN = "pin_artwork"
SERVICE_UNPIN = "unpin_artwork"
SERVICE_LIST = "list_pinned_artwork"

_TRACK_FIELDS = {
    vol.Optional("scope", default="album"): vol.In(SCOPES),
    vol.Optional("artist"): cv.string,
    vol.Optional("album"): cv.string,
    vol.Optional("title"): cv.string,
}
PIN_SCHEMA = vol.Schema({vol.Required("url"): cv.string, **_TRACK_FIELDS})
UNPIN_SCHEMA = vol.Schema(_TRACK_FIELDS)


def _playing_attributes(hass: HomeAssistant) -> dict | None:
    """Metadata of the player a Music Artwork Lighting entry is showing now."""
    managers = [m for m in hass.data.get(DOMAIN, {}).values() if hasattr(m, "_last_source_entity")]
    # Prefer an entry in an active session, then any that last showed a player.
    for manager in sorted(managers, key=lambda m: not m._session_active):
        state = hass.states.get(manager._last_source_entity) if manager._last_source_entity else None
        if state is not None and state.state in ("playing", "paused", "buffering"):
            return dict(state.attributes)
    return None


def _target(hass: HomeAssistant, data: dict) -> tuple[str, str, str]:
    """(scope, artist, album-or-title), filling gaps from what is playing."""
    scope = data.get("scope", "album")
    artist, album, title = data.get("artist"), data.get("album"), data.get("title")
    name = album if scope == "album" else title
    if not artist or not name:
        playing = _playing_attributes(hass)
        if playing is None:
            raise ServiceValidationError(
                "Nothing is playing. Give an artist and an album (or a title for scope: track)."
            )
        now_artist, now_album, now_title = track_identity(playing)
        artist = artist or now_artist
        name = name or (now_album if scope == "album" else now_title)
    if not artist or not name:
        raise ServiceValidationError(
            f"The current player reports no {'album' if scope == 'album' else 'title'}. "
            + ("Give the album name (it then also matches this player's tracks from that album), "
               "or use scope: track." if scope == "album" else "Give the title explicitly.")
        )
    return scope, artist, name


async def _async_pin(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    url = call.data["url"].strip()
    if not valid_image_url(url):
        raise ServiceValidationError("Use an http(s) image URL or a Home Assistant path like /local/cover.gif")
    scope, artist, name = _target(hass, call.data)
    # Load it once now, so a typo fails here instead of silently at playback.
    try:
        await ArtworkFetcher(hass, async_get_clientsession(hass)).async_fetch(url)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as err:
        raise ServiceValidationError(f"Could not load an image from {url}: {safe_error_text(err)}") from err
    pins = await async_get_pins(hass)
    await pins.async_pin(url, scope, artist, name)
    return {"scope": scope, "artist": artist, "name": name, "url": url}


async def _async_unpin(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    scope, artist, name = _target(hass, call.data)
    pins = await async_get_pins(hass)
    removed = await pins.async_unpin(scope, artist, name)
    return {"scope": scope, "artist": artist, "name": name, "removed": removed}


async def _async_list(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    return {"pins": (await async_get_pins(hass)).pins()}


def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_PIN):
        return

    async def pin(call: ServiceCall) -> ServiceResponse:
        return await _async_pin(hass, call)

    async def unpin(call: ServiceCall) -> ServiceResponse:
        return await _async_unpin(hass, call)

    async def list_pins(call: ServiceCall) -> ServiceResponse:
        return await _async_list(hass, call)

    hass.services.async_register(DOMAIN, SERVICE_PIN, pin, PIN_SCHEMA, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_UNPIN, unpin, UNPIN_SCHEMA, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_LIST, list_pins, vol.Schema({}), SupportsResponse.ONLY)
