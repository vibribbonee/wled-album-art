"""Which player owns the room, end to end through the real coordinator."""
from __future__ import annotations

import io
from datetime import timedelta

from homeassistant.util import dt as dt_util
from PIL import Image
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, async_fire_time_changed, async_mock_service,
)

from custom_components.wled_album_art.const import DOMAIN

FIRST = "media_player.living_room"
SECOND = "media_player.kitchen"
LIGHT = "light.room"


def _png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buffer, "PNG")
    return buffer.getvalue()


async def _setup(hass, aioclient_mock, **options):
    for name, color in (("first", (255, 0, 0)), ("second", (0, 0, 255))):
        aioclient_mock.get(f"http://covers.test/{name}.png", content=_png(color))
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": FIRST, "target_entity": "",
    }, options={
        "source_entities": [FIRST, SECOND], "target_entity": "",
        "theme_light_entities": [LIGHT], "source_stabilization": 0.3,
        "online_artwork_lookup": False, "end_grace_seconds": 10, **options,
    })
    hass.states.async_set(LIGHT, "on", {"rgb_color": [255, 255, 255], "brightness": 128,
                                        "supported_color_modes": ["rgb"], "color_mode": "rgb"})
    for player in (FIRST, SECOND):
        hass.states.async_set(player, "idle")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    async_mock_service(hass, "light", "turn_on")
    async_mock_service(hass, "light", "turn_off")
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.data[DOMAIN][entry.entry_id]


def _play(hass, player, cover, state="playing", **extra):
    hass.states.async_set(player, state, {
        "media_title": f"Song on {player}", "media_artist": "Artist",
        "media_content_type": "music", "entity_picture": f"http://covers.test/{cover}.png",
        **extra,
    })


async def _settle(hass, seconds=2):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_first_player_in_the_list_owns_the_room(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock)
    _play(hass, SECOND, "second")
    await _settle(hass)
    assert manager._session_active and manager._last_source_entity == SECOND

    _play(hass, FIRST, "first")
    await _settle(hass)
    assert manager._last_source_entity == FIRST, "a higher-priority player takes over"

    hass.states.async_set(FIRST, "idle")
    await _settle(hass)
    assert manager._last_source_entity == SECOND, "the room falls back to the next player"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ignored_inputs_and_plain_video_never_start_a_session(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock, ignored_inputs="HDMI 1")
    _play(hass, FIRST, "first", source="hdmi-1")
    hass.states.async_set(SECOND, "playing", {"media_content_type": "video", "media_title": "A film",
                                              "entity_picture": "http://covers.test/second.png"})
    await _settle(hass)
    assert not manager._session_active
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pause_ends_after_the_grace_period_unless_set_to_hold(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock)
    _play(hass, FIRST, "first")
    await _settle(hass)
    assert manager._session_active
    _play(hass, FIRST, "first", state="paused")
    await _settle(hass, 3)
    assert manager._session_active, "a short pause keeps the scene"
    await _settle(hass, 15)
    assert not manager._session_active, "an abandoned pause ends the session"

    hass.config_entries.async_update_entry(entry, options={**entry.options, "pause_behavior": "hold"})
    await hass.async_block_till_done(wait_background_tasks=True)
    _play(hass, FIRST, "first")
    await _settle(hass)
    assert manager._session_active
    _play(hass, FIRST, "first", state="paused")
    await _settle(hass, 3)
    await _settle(hass, 30)
    assert manager._session_active, "hold keeps a paused session"
    assert await hass.config_entries.async_unload(entry.entry_id)


def _play_without_cover(hass, player, title="Next song"):
    hass.states.async_set(player, "playing", {
        "media_title": title, "media_artist": "Artist", "media_content_type": "music",
    })


async def test_a_track_without_a_cover_mid_session_keeps_the_previous_one(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock)
    _play(hass, FIRST, "first")
    await _settle(hass)
    assert manager.status.startswith("Playing")
    shown = manager._last_key

    _play_without_cover(hass, FIRST)
    await _settle(hass)
    assert manager._session_active
    assert manager.status.startswith("Playing without cover art — keeping the previous artwork")
    assert manager._last_key == shown, "the scene on the lights is left alone"
    assert manager._current_title == "Next song"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_new_player_without_a_cover_waits_for_one(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock)
    _play_without_cover(hass, SECOND, "No cover yet")
    await _settle(hass)
    assert not manager._session_active
    assert manager.status.startswith(f"Waiting for artwork from {SECOND}")
    assert manager._current_title == "No cover yet"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_without_waiting_a_coverless_track_gets_the_fallback_colour(hass, aioclient_mock):
    entry, manager = await _setup(hass, aioclient_mock, no_art_behavior="fallback_color")
    _play_without_cover(hass, FIRST)
    await _settle(hass)
    assert manager._last_key is not None and manager._last_key[0] == "no_art"
    assert manager._last_key[-1] == "start"
    assert manager.status.startswith("Playing")

    await manager.async_update()
    assert manager.status.endswith("fallback scene unchanged"), "nothing is sent twice"
    assert await hass.config_entries.async_unload(entry.entry_id)
