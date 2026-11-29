"""Pinned artwork beats the player's cover, survives restarts, and validates input."""
from __future__ import annotations

import io

import pytest
from homeassistant.exceptions import ServiceValidationError
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.wled_album_art.const import DOMAIN

SOURCE = "media_player.speaker"
LIGHT = "light.room"
PLAYER_COVER = "http://player.test/cover.png"
PINNED = "http://covers.test/get-up.gif"


def _png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, "PNG")
    return buffer.getvalue()


async def _setup(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": SOURCE, "target_entity": "",
    }, options={
        "source_entities": [SOURCE], "target_entity": "", "theme_light_entities": [LIGHT],
        "source_stabilization": 0.3, "online_artwork_lookup": False,
    })
    hass.states.async_set(LIGHT, "on", {"rgb_color": [255, 255, 255], "brightness": 128,
                                        "supported_color_modes": ["rgb"], "color_mode": "rgb"})
    hass.states.async_set(SOURCE, "idle")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.data[DOMAIN][entry.entry_id]


def _play(hass):
    hass.states.async_set(SOURCE, "playing", {
        "media_title": "Super Shy", "media_artist": "NewJeans", "media_album_name": "Get Up",
        "media_content_type": "music", "entity_picture": PLAYER_COVER,
    })


async def _refresh(hass, manager):
    await manager.async_update(force=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_pinned_album_artwork_is_used_and_can_be_unpinned(hass, aioclient_mock):
    aioclient_mock.get(PLAYER_COVER, content=_png((0, 0, 255)))
    aioclient_mock.get(PINNED, content=_png((255, 0, 0)))
    entry, manager = await _setup(hass)
    async_mock_service(hass, "light", "turn_on")
    _play(hass)
    await _refresh(hass, manager)
    assert manager.artwork_attributes()["artwork_provider"] == "player"

    response = await hass.services.async_call(
        DOMAIN, "pin_artwork", {"url": PINNED}, blocking=True, return_response=True)
    assert response == {"scope": "album", "artist": "NewJeans", "name": "Get Up", "url": PINNED}
    await _refresh(hass, manager)
    assert manager.artwork_attributes()["artwork_provider"] == "pinned"
    assert "pinned" in manager.artwork_attributes()["artwork_match_description"]
    assert manager._last_theme_palette[0][0] > 200, "the room takes its colours from the pinned image"

    listed = await hass.services.async_call(
        DOMAIN, "list_pinned_artwork", {}, blocking=True, return_response=True)
    assert [pin["url"] for pin in listed["pins"]] == [PINNED]

    # Pins survive reloading the integration.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = hass.data[DOMAIN][entry.entry_id]
    await _refresh(hass, manager)
    assert manager.artwork_attributes()["artwork_provider"] == "pinned"

    await hass.services.async_call(DOMAIN, "unpin_artwork", {}, blocking=True)
    await _refresh(hass, manager)
    assert manager.artwork_attributes()["artwork_provider"] == "player"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_broken_pin_is_refused_and_nothing_playing_needs_details(hass, aioclient_mock):
    aioclient_mock.get(PINNED, status=404)
    entry, _ = await _setup(hass)
    with pytest.raises(ServiceValidationError, match="Nothing is playing"):
        await hass.services.async_call(DOMAIN, "pin_artwork", {"url": PINNED}, blocking=True)
    with pytest.raises(ServiceValidationError, match="Could not load"):
        await hass.services.async_call(DOMAIN, "pin_artwork", {
            "url": PINNED, "artist": "NewJeans", "album": "Get Up"}, blocking=True)
    with pytest.raises(ServiceValidationError, match="http"):
        await hass.services.async_call(DOMAIN, "pin_artwork", {
            "url": "file:///etc/passwd", "artist": "a", "album": "b"}, blocking=True)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_album_pin_matches_a_player_that_reports_no_album(hass, aioclient_mock):
    aioclient_mock.get(PLAYER_COVER, content=_png((0, 0, 255)))
    aioclient_mock.get(PINNED, content=_png((255, 0, 0)))
    aioclient_mock.get("https://api.deezer.com/search", json={"data": [
        {"title": "Super Shy", "artist": {"name": "NewJeans"}, "album": {"title": "Super Shy"}},
        {"title": "Super Shy", "artist": {"name": "NewJeans"}, "album": {"title": "NewJeans 2nd EP 'Get Up'"}},
    ]})
    entry, manager = await _setup(hass)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "online_artwork_lookup": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    async_mock_service(hass, "light", "turn_on")
    await hass.services.async_call(DOMAIN, "pin_artwork", {
        "url": PINNED, "artist": "NewJeans", "album": "Get Up"}, blocking=True)

    hass.states.async_set(SOURCE, "playing", {
        "media_title": "Super Shy", "media_artist": "NewJeans",
        "media_content_type": "music", "entity_picture": PLAYER_COVER,
    })
    await _refresh(hass, manager)
    await _refresh(hass, manager)
    assert manager.artwork_attributes()["artwork_provider"] == "pinned"
    deezer_calls = [url for method, url, *_ in aioclient_mock.mock_calls if "deezer" in str(url)]
    await _refresh(hass, manager)
    assert len([url for method, url, *_ in aioclient_mock.mock_calls if "deezer" in str(url)]) == len(deezer_calls), \
        "the album is looked up once per track"
    assert await hass.config_entries.async_unload(entry.entry_id)
