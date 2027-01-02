"""The Configure form, both pages, as the UI submits it."""
from __future__ import annotations

from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wled_album_art.const import DOMAIN

SOURCE = "media_player.speaker"
LIGHT = "light.room"


async def test_configure_saves_validated_options_and_legacy_switches(hass):
    hass.states.async_set(SOURCE, "idle")
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": SOURCE, "target_entity": "",
    }, options={"source_entities": [SOURCE], "target_entity": "", "theme_light_entities": [LIGHT]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "playback": {"source_entities": [SOURCE], "source_stabilization": 1.5},
        "outputs": {"theme_light_entities": [LIGHT], "wled_pin": "", "device_warmup_delay_seconds": 12},
    })
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tuning"
    sections = result["data_schema"].schema
    assert "matrix" not in {str(key) for key in sections}, "no matrix settings without a matrix"

    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "session_end": {"room_end_behavior": "turn_off", "pause_behavior": "hold", "end_grace_seconds": 20},
        "artwork": {"animated_artwork": True, "online_artwork_lookup": False,
                    "artwork_provider_1": "deezer", "artwork_provider_2": "disabled",
                    "artwork_provider_3": "disabled", "artwork_provider_4": "disabled",
                    "artwork_provider_5": "apple"},
        "source_filter": {"ignored_inputs": ["HDMI 1", "HDMI 1 ", "TV"]},
        "no_art": {"no_art_behavior": "fallback_color", "no_art_during_session_behavior": "keep_previous"},
        "power": {"auto_power_mode": "none"},
        "room_lighting": {"theme_color_mode": "palette", "theme_light_transition": 1.0,
                          "theme_fade_mode": "colors", "theme_color_adjustments": "both"},
    })
    assert result["type"] is FlowResultType.CREATE_ENTRY
    options = entry.options
    assert options["room_end_behavior"] == "turn_off"
    assert options["theme_lights_turn_on"] is False, "legacy switch follows the power choice"
    assert options["prevent_dark_theme_colors"] and options["balance_theme_spectrum"]
    assert options["artwork_providers"] == ["deezer", "apple"]
    assert options["ignored_inputs"] == "HDMI 1, TV"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_without_a_matrix(hass):
    hass.states.async_set(SOURCE, "idle")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"source_entity": SOURCE})
    assert result["type"] is FlowResultType.CREATE_ENTRY, result.get("errors")
    assert result["title"] == f"Music lighting → {SOURCE}"
    assert result["data"]["target_entity"] == ""
    await hass.async_block_till_done()


async def test_text_fields_can_be_emptied(hass):
    hass.states.async_set(SOURCE, "idle")
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["rgb"]})
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": SOURCE, "target_entity": "", "wled_pin": "1234",
    }, options={"source_entities": [SOURCE], "target_entity": "", "theme_light_entities": [LIGHT],
                "wled_pin": "1234", "lastfm_api_key": "key", "theaudiodb_api_key": "key", "ignored_inputs": "TV"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # An emptied field is not sent at all.
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "playback": {"source_entities": [SOURCE], "source_stabilization": 1.5},
        "outputs": {"theme_light_entities": [LIGHT], "device_warmup_delay_seconds": 12},
    })
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {str(key): {} for key in result["data_schema"].schema})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    for field in ("wled_pin", "lastfm_api_key", "theaudiodb_api_key", "ignored_inputs"):
        assert entry.options[field] == "", field
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ignored_inputs_are_offered_from_the_players(hass):
    hass.states.async_set(SOURCE, "idle", {"source_list": ["Bluetooth", "TV", "Wi-Fi"]})
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Music lighting", data={
        "source_entity": SOURCE, "target_entity": "",
    }, options={"source_entities": [SOURCE], "target_entity": "", "ignored_inputs": "Old input"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "playback": {"source_entities": [SOURCE], "source_stabilization": 1.5},
        "outputs": {"device_warmup_delay_seconds": 12},
    })
    field = next(value for key, value in result["data_schema"].schema.items() if str(key) == "source_filter")
    picker = next(value for key, value in field.schema.schema.items() if str(key) == "ignored_inputs")
    assert picker.config["options"] == ["Old input", "Bluetooth", "TV", "Wi-Fi"]
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
