"""A whole session against a fake WLED matrix: off before, artwork during, off after."""
from __future__ import annotations

import io
from datetime import timedelta

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.wled_album_art.const import DOMAIN

SOURCE = "media_player.speaker"
WLED = "http://192.168.0.50"
COVER = "http://covers.test/cover.png"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 40, 120)).save(buffer, "PNG")
    return buffer.getvalue()


def _fake_wled(aioclient_mock):
    aioclient_mock.get(f"{WLED}/json/state", json={
        "on": False, "bri": 90, "ps": -1,
        "seg": [{"id": 0, "fx": 0, "on": True, "bri": 255, "col": [[255, 160, 0]]}],
    })
    aioclient_mock.get(f"{WLED}/json/info", json={"leds": {"matrix": {"w": 32, "h": 32}}, "ver": "0.16.0"})
    aioclient_mock.get(f"{WLED}/json/eff", json=["Solid", "Blink", "Image"])
    aioclient_mock.get(f"{WLED}/edit", json=[])
    aioclient_mock.post(f"{WLED}/upload", text="File uploaded")
    aioclient_mock.post(f"{WLED}/json/state", json={"success": True})
    aioclient_mock.get(COVER, content=_png())


def _posted_states(aioclient_mock) -> list[dict]:
    return [data for method, url, data, _ in aioclient_mock.mock_calls
            if method == "POST" and str(url).endswith("/json/state") and isinstance(data, dict)]


async def _settle(hass, seconds=2):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_matrix_shows_the_cover_and_goes_back_off(hass, aioclient_mock):
    _fake_wled(aioclient_mock)
    wled_entry = MockConfigEntry(domain="wled", data={"host": "192.168.0.50"})
    wled_entry.add_to_hass(hass)
    matrix = er.async_get(hass).async_get_or_create(
        "light", "wled", "matrix-1", config_entry=wled_entry, suggested_object_id="matrix").entity_id
    hass.states.async_set(matrix, "off", {"supported_color_modes": ["rgb"]})
    hass.states.async_set(SOURCE, "idle")

    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music artwork", data={
        "source_entity": SOURCE, "target_entity": matrix,
    }, options={
        "source_entities": [SOURCE], "target_entity": matrix, "source_stabilization": 0.3,
        "online_artwork_lookup": False, "end_grace_seconds": 5, "device_warmup_delay_seconds": 0,
        "matrix_end_behavior": "turn_off",
    })
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = hass.data[DOMAIN][entry.entry_id]

    hass.states.async_set(SOURCE, "playing", {
        "media_title": "Super Shy", "media_artist": "NewJeans", "media_content_type": "music",
        "entity_picture": COVER,
    })
    await _settle(hass)
    uploads = [url for method, url, *_ in aioclient_mock.mock_calls
               if method == "POST" and str(url).endswith("/upload")]
    assert uploads, manager.status
    output = manager.matrix_outputs[0]
    assert (output.width, output.height) == (32, 32), "size comes from WLED"
    assert output.last_result == "updated", manager.status
    assert any(state.get("on") is True for state in _posted_states(aioclient_mock)), "matrix was switched on"

    hass.states.async_set(SOURCE, "idle")
    await _settle(hass, 10)
    await _settle(hass, 10)
    assert not manager._session_active, manager.status
    assert _posted_states(aioclient_mock)[-1].get("on") is False, "matrix goes back off after the music"
    assert await hass.config_entries.async_unload(entry.entry_id)
