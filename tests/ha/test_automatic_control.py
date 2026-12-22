"""Automatic control stays as the user left it, also across a restart."""
from __future__ import annotations

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wled_album_art.const import DOMAIN

SOURCE = "media_player.speaker"
LIGHT = "light.room"


async def test_automatic_control_off_survives_a_restart(hass):
    hass.states.async_set(SOURCE, "idle")
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": SOURCE, "target_entity": "",
    }, options={"source_entities": [SOURCE], "target_entity": "", "theme_light_entities": [LIGHT],
                "online_artwork_lookup": False})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_automatic_control")
    assert hass.states.get(switch).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert hass.states.get(switch).state == "off"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off", "a restart must not switch automatic control back on"

    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "on"
