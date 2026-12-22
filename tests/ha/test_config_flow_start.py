"""The first form on a fresh Home Assistant: nothing to pick, or only one choice."""
from __future__ import annotations

from homeassistant.data_entry_flow import FlowResultType

from custom_components.wled_album_art.const import CONF_SOURCE_ENTITY, DOMAIN


async def test_no_player_says_what_to_add(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_player"


async def test_the_only_player_is_already_picked(hass):
    hass.states.async_set("media_player.speaker", "idle")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    source = next(k for k in result["data_schema"].schema if k == CONF_SOURCE_ENTITY)
    assert source.default() == "media_player.speaker"
