"""A music session must put room lights back as they were, even across restarts."""
from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import ServiceCall
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.wled_album_art.const import DOMAIN

SOURCE = "media_player.speaker"
LIGHT = "light.room"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=f"Music lighting → {SOURCE}",
        data={"source_entity": SOURCE, "target_entity": ""},
        options={
            "source_entities": [SOURCE],
            "target_entity": "",
            "theme_light_entities": [LIGHT],
            "source_stabilization": 0.3,
            "online_artwork_lookup": False,
            # No cover needed: the light turns on in the fallback colour.
            "no_art_behavior": "fallback_color",
            "no_art_during_session_behavior": "fallback_color",
            "no_art_brightness": 60,
            "room_end_behavior": "restore_color",
        },
    )


def _fake_lights(hass):
    """light.turn_on/off that really change the entity's state, like a device would."""
    calls = []
    latest: dict = {}

    def _report_later(entity_id, state, attributes):
        # Real bulbs confirm a command a moment after the service call returns;
        # the last command sent is the one the bulb ends up in.
        latest[entity_id] = (state, attributes)

        def report(_now):
            if entity_id in latest:
                hass.states.async_set(entity_id, *latest.pop(entity_id))

        async_call_later(hass, 1, report)

    async def turn_on(call: ServiceCall):
        calls.append(("on", dict(call.data)))
        attrs = {"rgb_color": call.data.get("rgb_color", [255, 255, 255]),
                 "brightness": call.data.get("brightness", 255),
                 "supported_color_modes": ["rgb"], "color_mode": "rgb"}
        for entity_id in _ids(call):
            _report_later(entity_id, "on", attrs)

    async def turn_off(call: ServiceCall):
        calls.append(("off", dict(call.data)))
        for entity_id in _ids(call):
            _report_later(entity_id, "off", {"supported_color_modes": ["rgb"]})

    hass.services.async_register("light", "turn_on", turn_on)
    hass.services.async_register("light", "turn_off", turn_off)
    return calls


def _ids(call: ServiceCall) -> list[str]:
    ids = call.data.get("entity_id", [])
    return [ids] if isinstance(ids, str) else list(ids)


class _Clock:
    """One clock for HA's timers and the integration's monotonic deadlines."""

    def __init__(self) -> None:
        self.offset = 0.0
        self._wall = dt_util.utcnow()
        self._mono = time.monotonic()

    def monotonic(self) -> float:
        return self._mono + self.offset

    async def advance(self, hass, seconds: float) -> None:
        step = 1.0
        target = self.offset + seconds
        while self.offset < target:
            self.offset = min(target, self.offset + step)
            async_fire_time_changed(hass, self._wall + timedelta(seconds=self.offset))
            await hass.async_block_till_done(wait_background_tasks=True)


CLOCK: _Clock | None = None


@pytest.fixture(autouse=True)
def clock():
    global CLOCK
    CLOCK = _Clock()
    with patch("custom_components.wled_album_art.manager.time.monotonic", CLOCK.monotonic):
        yield CLOCK


async def _settle(hass, seconds: float = 60) -> None:
    await CLOCK.advance(hass, seconds)


def _play(hass, title="Super Shy"):
    hass.states.async_set(SOURCE, "playing", {
        "media_title": title, "media_artist": "NewJeans", "media_album_name": "Get Up",
        "media_content_type": "music",
    })


async def _start(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    # Loading the integration sets up HA's light component, which registers
    # the real services; put the fake device services back on top.
    _fake_lights(hass)
    await _settle(hass)


async def _restart(hass, entry):
    """Stop and start like a Home Assistant restart.

    Home Assistant does not unload integrations on shutdown, so nothing is
    restored on the way down: the lights stay lit and only the session journal
    on disk knows what they looked like before the music.
    """
    manager = type(hass.data[DOMAIN][entry.entry_id])
    with patch.object(manager, "_async_restore_saved_state", AsyncMock(return_value=False)):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    lit = hass.states.get(LIGHT)
    # Lights come up after the integration: unavailable first, then as they were.
    hass.states.async_set(LIGHT, "unavailable", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    _fake_lights(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(LIGHT, lit.state, lit.attributes)
    await _settle(hass)


async def test_light_that_was_off_goes_off_again_without_restart(hass):
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    hass.states.async_set(SOURCE, "idle")
    entry = _entry()
    entry.add_to_hass(hass)
    await _start(hass, entry)

    _play(hass)
    await _settle(hass)
    assert hass.states.get(LIGHT).state == "on"

    hass.states.async_set(SOURCE, "idle")
    await _settle(hass)
    assert hass.states.get(LIGHT).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _settle(hass, 5)


async def test_light_that_was_off_goes_off_again_after_restarts_mid_song(hass):
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    hass.states.async_set(SOURCE, "idle")
    entry = _entry()
    entry.add_to_hass(hass)
    await _start(hass, entry)

    _play(hass)
    await _settle(hass)
    assert hass.states.get(LIGHT).state == "on"

    # Home Assistant restarts twice while the song keeps playing.
    await _restart(hass, entry)
    assert hass.states.get(LIGHT).state == "on"
    await _restart(hass, entry)
    assert hass.states.get(LIGHT).state == "on"

    hass.states.async_set(SOURCE, "idle")
    await _settle(hass)
    assert hass.states.get(LIGHT).state == "off", "the light was off before the music started"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _settle(hass, 5)


async def test_switching_a_light_on_ourselves_is_not_a_device_reboot(hass):
    """Our own power-on must not trigger the reconnect warm-up hold."""
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    hass.states.async_set(SOURCE, "idle")
    entry = _entry()
    entry.add_to_hass(hass)
    await _start(hass, entry)
    manager = hass.data[DOMAIN][entry.entry_id]

    _play(hass)
    await _settle(hass, 3)
    assert hass.states.get(LIGHT).state == "on"
    assert LIGHT not in manager._device_ready_after
    assert "powering up" not in manager.status

    # A light that switches on by itself still gets the warm-up.
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    await hass.async_block_till_done()
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["rgb"], "color_mode": "rgb"})
    await hass.async_block_till_done()
    assert LIGHT in manager._device_ready_after
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _settle(hass, 5)
