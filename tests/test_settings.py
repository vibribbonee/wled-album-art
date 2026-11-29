"""One options parser for startup and live changes."""
from __future__ import annotations

from wled_album_art_under_test.settings import normalize_input_name, parse_settings

MATRIX = "light.matrix"
LIGHTS = ["light.a", "light.b"]


def _settings(**options):
    return parse_settings({"target_entity": MATRIX, "theme_light_entities": LIGHTS, **options}, {})


def test_out_of_range_values_are_clamped_like_the_options_form() -> None:
    settings = _settings(
        source_stabilization=0, end_grace_seconds=9999, transition_seconds=99,
        image_zoom=10, no_art_brightness=-5, device_warmup_delay_seconds=500,
    )
    assert settings.source_stabilization == 0.3
    assert settings.end_grace_seconds == 300
    assert settings.transition_seconds == 5.0
    assert settings.image_zoom == 100
    assert settings.no_art_brightness == 0
    assert settings.device_warmup_seconds == 60


def test_unknown_choices_fall_back_to_defaults() -> None:
    defaults = _settings()
    settings = _settings(pause_behavior="end_immediately", no_art_behavior="nope",
                         image_crop_position="sideways")
    assert settings.pause_behavior == defaults.pause_behavior == "end_after_grace"
    assert settings.no_art_behavior == defaults.no_art_behavior
    assert settings.image_crop_position == defaults.image_crop_position


def test_power_mode_controls_each_output() -> None:
    assert (_settings(auto_power_mode="theme").matrix_turn_on,
            _settings(auto_power_mode="theme").theme_lights_turn_on) == (False, True)
    only_lights = parse_settings({"theme_light_entities": LIGHTS, "auto_power_mode": "theme"}, {})
    assert only_lights.auto_power_mode == "all" and not only_lights.matrix_turn_on
    legacy = _settings(matrix_turn_on=False, theme_lights_turn_on=True)
    assert legacy.auto_power_mode == "theme"


def test_matrix_light_is_never_also_a_room_light() -> None:
    settings = _settings(theme_light_entities=[MATRIX, "light.a"])
    assert settings.theme_light_entities == ("light.a",)


def test_colour_adjustments_and_fade_mode_accept_legacy_switches() -> None:
    legacy = _settings(prevent_dark_theme_colors=True, balance_theme_spectrum=False,
                       fade_theme_lights_with_matrix=True)
    assert legacy.theme_color_adjustments == "avoid_dark"
    assert legacy.prevent_dark_theme_colors and not legacy.balance_theme_spectrum
    assert legacy.theme_fade_mode == "matrix_black"


def test_bad_fallback_colour_and_filename_are_repaired() -> None:
    settings = _settings(no_art_color=[1, 2], filename="../../etc/cover")
    assert len(settings.no_art_color) == 3
    assert settings.filename_prefix == "cover"


def test_legacy_single_source_entries_still_work() -> None:
    settings = parse_settings({}, {"source_entity": "media_player.old"})
    assert settings.selected_source_entities == ("media_player.old",)
    assert settings.legacy_source_fallback


def test_changed_fields_names_what_a_live_edit_touched() -> None:
    assert _settings(image_zoom=150).changed_fields(_settings()) == {"image_zoom"}


def test_input_names_compare_without_punctuation() -> None:
    assert normalize_input_name("HDMI-1") == normalize_input_name("hdmi 1")


def test_album_pins_match_decorated_catalog_titles(tmp_path) -> None:
    from wled_album_art_under_test.artwork_pins import ArtworkPins

    pins = ArtworkPins.__new__(ArtworkPins)
    pins._pins = {"album:newjeans|getup": {"url": "u", "name": "Get Up", "scope": "album"}}
    assert pins.album_url("NewJeans", "NewJeans 2nd EP 'Get Up'") == "u"
    assert pins.album_url("NewJeans", "Get Up") == "u"
    assert pins.album_url("NewJeans", "NewJeans 'Super Shy'") is None
    assert pins.album_url("NewJeans", "Getup Remixes") is None, "whole words only"
    assert pins.album_url("Other Artist", "Get Up") is None
