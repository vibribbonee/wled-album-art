"""One reading of an entry's options, shared by startup and live changes.

Startup and the live-options path used to parse every option separately, and
the two drifted apart (different clamps, different power rules). Both now build
a ``Settings`` from the same function, so a value behaves the same whether it
was set before a restart or changed from the dashboard.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import PurePosixPath

from .const import (
    AUTO_POWER_MODES,
    CONF_ANIMATED_ARTWORK,
    CONF_AUTO_DETECT_SIZE,
    CONF_AUTO_POWER_MODE,
    CONF_BALANCE_THEME_SPECTRUM,
    CONF_BLACK_PAUSE,
    CONF_DEVICE_WARMUP_DELAY,
    CONF_END_GRACE,
    CONF_FADE_THEME_WITH_MATRIX,
    CONF_FADE_TO_BLACK,
    CONF_FILENAME,
    CONF_HEIGHT,
    CONF_IGNORED_INPUTS,
    CONF_IMAGE_BACKGROUND_BRIGHTNESS,
    CONF_IMAGE_BLUR_STRENGTH,
    CONF_IMAGE_CROP_POSITION,
    CONF_IMAGE_FIT,
    CONF_IMAGE_ZOOM,
    CONF_MATRIX_OUTPUT_ENABLED,
    CONF_MATRIX_TURN_ON,
    CONF_NO_ART_BEHAVIOR,
    CONF_NO_ART_BRIGHTNESS,
    CONF_NO_ART_COLOR,
    CONF_NO_ART_DURING_SESSION,
    CONF_ONLINE_ARTWORK_LOOKUP,
    CONF_PAUSE_BEHAVIOR,
    CONF_PIN,
    CONF_PREVENT_DARK_COLORS,
    CONF_SEGMENT_ID,
    CONF_SOURCE_ENTITIES,
    CONF_SOURCE_ENTITY,
    CONF_SOURCE_STABILIZATION,
    CONF_THEME_COLOR_ADJUSTMENTS,
    CONF_THEME_COLOR_MODE,
    CONF_THEME_FADE_MODE,
    CONF_THEME_LIGHT_ENTITIES,
    CONF_THEME_LIGHT_TRANSITION,
    CONF_THEME_TURN_ON,
    CONF_TRANSITION_SECONDS,
    CONF_TRANSITION_STYLE,
    CONF_WIDTH,
    DEFAULT_ANIMATED_ARTWORK,
    DEFAULT_AUTO_DETECT_SIZE,
    DEFAULT_BALANCE_THEME_SPECTRUM,
    DEFAULT_BLACK_PAUSE,
    DEFAULT_DEVICE_WARMUP_DELAY,
    DEFAULT_END_GRACE,
    DEFAULT_FADE_THEME_WITH_MATRIX,
    DEFAULT_FADE_TO_BLACK,
    DEFAULT_FILENAME,
    DEFAULT_HEIGHT,
    DEFAULT_IMAGE_BACKGROUND_BRIGHTNESS,
    DEFAULT_IMAGE_BLUR_STRENGTH,
    DEFAULT_IMAGE_CROP_POSITION,
    DEFAULT_IMAGE_FIT,
    DEFAULT_IMAGE_ZOOM,
    DEFAULT_MATRIX_OUTPUT_ENABLED,
    DEFAULT_MATRIX_TURN_ON,
    DEFAULT_NO_ART_BEHAVIOR,
    DEFAULT_NO_ART_BRIGHTNESS,
    DEFAULT_NO_ART_COLOR,
    DEFAULT_NO_ART_DURING_SESSION,
    DEFAULT_ONLINE_ARTWORK_LOOKUP,
    DEFAULT_PAUSE_BEHAVIOR,
    DEFAULT_PREVENT_DARK_COLORS,
    DEFAULT_SEGMENT_ID,
    DEFAULT_SOURCE_STABILIZATION,
    DEFAULT_THEME_COLOR_MODE,
    DEFAULT_THEME_LIGHT_TRANSITION,
    DEFAULT_THEME_TURN_ON,
    DEFAULT_TRANSITION_SECONDS,
    DEFAULT_TRANSITION_STYLE,
    DEFAULT_WIDTH,
    IMAGE_CROP_POSITIONS,
    NO_ART_BEHAVIORS,
    NO_ART_DURING_SESSION_BEHAVIORS,
    THEME_COLOR_ADJUSTMENT_MODES,
    THEME_FADE_MODES,
)
from .selection import configured_matrix_entities, normalize_entity_list

PAUSE_BEHAVIORS = ("end_after_grace", "hold")


def normalize_input_name(value) -> str:
    """Ignore punctuation and case when comparing player inputs ("HDMI 1" == "hdmi-1")."""
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _number(options: dict, key: str, default, low, high, kind=float):
    try:
        value = kind(options.get(key, default))
    except (TypeError, ValueError):
        value = kind(default)
    return max(low, min(high, value))


def _choice(options: dict, key: str, default: str, allowed) -> str:
    value = str(options.get(key, default))
    return value if value in allowed else default


@dataclass(frozen=True)
class Settings:
    """Validated runtime values for one Music Artwork Lighting entry."""

    target_entities: tuple[str, ...]
    matrix_output_enabled: bool
    matrix_turn_on: bool
    theme_lights_turn_on: bool
    auto_power_mode: str
    pin: str
    selected_source_entities: tuple[str, ...]
    legacy_source_fallback: bool
    ignored_inputs: frozenset[str]
    source_stabilization: float
    width: int
    height: int
    auto_detect_size: bool
    image_fit: str
    image_crop_position: str
    image_zoom: int
    image_blur_strength: int
    image_background_brightness: int
    filename_prefix: str
    segment_id: int
    transition_style: str
    transition_seconds: float
    fade_to_black: bool
    theme_fade_mode: str
    black_pause: float
    device_warmup_seconds: int
    animated_artwork_enabled: bool
    theme_light_entities: tuple[str, ...]
    theme_color_mode: str
    no_art_behavior: str
    no_art_during_session_behavior: str
    no_art_color: tuple[int, int, int]
    no_art_brightness: int
    online_artwork_lookup_enabled: bool
    theme_light_transition: float
    theme_color_adjustments: str
    end_grace_seconds: int
    pause_behavior: str

    @property
    def matrix_enabled(self) -> bool:
        return bool(self.target_entities)

    @property
    def fade_theme_lights_with_matrix(self) -> bool:
        return self.theme_fade_mode == "matrix_black"

    @property
    def prevent_dark_theme_colors(self) -> bool:
        return self.theme_color_adjustments in {"avoid_dark", "both"}

    @property
    def balance_theme_spectrum(self) -> bool:
        return self.theme_color_adjustments in {"balance", "both"}

    def changed_fields(self, other: "Settings") -> set[str]:
        return {
            item.name for item in fields(self)
            if getattr(self, item.name) != getattr(other, item.name)
        }


def _power(options: dict, matrix_enabled: bool, has_theme_lights: bool) -> tuple[bool, bool, str]:
    """Return (matrix_turn_on, theme_lights_turn_on, auto_power_mode)."""
    mode = options.get(CONF_AUTO_POWER_MODE)
    if mode in AUTO_POWER_MODES:
        matrix_on = matrix_enabled and mode in {"all", "matrix"}
        theme_on = has_theme_lights and mode in {"all", "theme"}
    else:
        matrix_on = matrix_enabled and bool(options.get(CONF_MATRIX_TURN_ON, DEFAULT_MATRIX_TURN_ON))
        theme_on = has_theme_lights and bool(options.get(CONF_THEME_TURN_ON, DEFAULT_THEME_TURN_ON))
    if matrix_enabled and has_theme_lights:
        mode = (
            "all" if matrix_on and theme_on
            else "matrix" if matrix_on
            else "theme" if theme_on
            else "none"
        )
    elif matrix_enabled or has_theme_lights:
        # The UI offers all/none when only one kind of output is selected.
        mode = "all" if (matrix_on or theme_on) else "none"
    else:
        mode = "none"
    return matrix_on, theme_on, mode


def _color_adjustments(options: dict) -> str:
    mode = str(options.get(CONF_THEME_COLOR_ADJUSTMENTS, ""))
    if mode in THEME_COLOR_ADJUSTMENT_MODES:
        return mode
    avoid_dark = bool(options.get(CONF_PREVENT_DARK_COLORS, DEFAULT_PREVENT_DARK_COLORS))
    balance = bool(options.get(CONF_BALANCE_THEME_SPECTRUM, DEFAULT_BALANCE_THEME_SPECTRUM))
    return (
        "both" if avoid_dark and balance
        else "avoid_dark" if avoid_dark
        else "balance" if balance
        else "none"
    )


def _no_art_color(options: dict) -> tuple[int, int, int]:
    try:
        color = tuple(max(0, min(255, int(channel)))
                      for channel in options.get(CONF_NO_ART_COLOR, DEFAULT_NO_ART_COLOR))
    except (TypeError, ValueError):
        color = ()
    return color if len(color) == 3 else tuple(DEFAULT_NO_ART_COLOR)


def parse_settings(options: dict, data: dict) -> Settings:
    """Read and validate an entry's options (``data`` holds pre-options values)."""
    options = dict(options)
    data = dict(data)
    targets = tuple(configured_matrix_entities(options, data))
    # Older configurations could assign the same light to both controllers.
    # Keep a single owner until the user next edits that configuration.
    theme_lights = tuple(
        entity_id for entity_id in normalize_entity_list(options.get(CONF_THEME_LIGHT_ENTITIES, []))
        if entity_id not in targets
    )
    matrix_on, theme_on, power_mode = _power(options, bool(targets), bool(theme_lights))

    raw_sources = options.get(CONF_SOURCE_ENTITIES)
    legacy_fallback = raw_sources is None
    if raw_sources is None:
        legacy = data.get(CONF_SOURCE_ENTITY)
        raw_sources = [legacy] if legacy else []

    raw_ignored = options.get(CONF_IGNORED_INPUTS, "")
    if isinstance(raw_ignored, str):
        raw_ignored = raw_ignored.replace("\n", ",").split(",")
    ignored = frozenset(name for name in map(normalize_input_name, raw_ignored or []) if name)

    filename = PurePosixPath(str(options.get(CONF_FILENAME, DEFAULT_FILENAME)).strip()).name
    if not filename.lower().endswith(".gif"):
        filename += ".gif"

    transition_style = str(options.get(CONF_TRANSITION_STYLE, DEFAULT_TRANSITION_STYLE))
    if transition_style in ("fade_black", "crossfade"):
        transition_style = "fade"

    fade_mode = str(options.get(CONF_THEME_FADE_MODE, ""))
    if fade_mode not in THEME_FADE_MODES:
        fade_mode = (
            "matrix_black"
            if options.get(CONF_FADE_THEME_WITH_MATRIX, DEFAULT_FADE_THEME_WITH_MATRIX)
            else "colors"
        )

    return Settings(
        target_entities=targets,
        matrix_output_enabled=bool(options.get(CONF_MATRIX_OUTPUT_ENABLED, DEFAULT_MATRIX_OUTPUT_ENABLED)),
        matrix_turn_on=matrix_on,
        theme_lights_turn_on=theme_on,
        auto_power_mode=power_mode,
        pin=str(options.get(CONF_PIN, data.get(CONF_PIN, "")) or ""),
        selected_source_entities=tuple(normalize_entity_list(raw_sources)),
        legacy_source_fallback=legacy_fallback,
        ignored_inputs=ignored,
        source_stabilization=_number(options, CONF_SOURCE_STABILIZATION, DEFAULT_SOURCE_STABILIZATION, 0.3, 10.0),
        width=_number(options, CONF_WIDTH, DEFAULT_WIDTH, 1, 256, int),
        height=_number(options, CONF_HEIGHT, DEFAULT_HEIGHT, 1, 256, int),
        auto_detect_size=bool(options.get(CONF_AUTO_DETECT_SIZE, DEFAULT_AUTO_DETECT_SIZE)),
        image_fit=str(options.get(CONF_IMAGE_FIT, DEFAULT_IMAGE_FIT)),
        image_crop_position=_choice(options, CONF_IMAGE_CROP_POSITION, DEFAULT_IMAGE_CROP_POSITION, IMAGE_CROP_POSITIONS),
        image_zoom=_number(options, CONF_IMAGE_ZOOM, DEFAULT_IMAGE_ZOOM, 100, 200, int),
        image_blur_strength=_number(options, CONF_IMAGE_BLUR_STRENGTH, DEFAULT_IMAGE_BLUR_STRENGTH, 0, 40, int),
        image_background_brightness=_number(
            options, CONF_IMAGE_BACKGROUND_BRIGHTNESS, DEFAULT_IMAGE_BACKGROUND_BRIGHTNESS, 0, 100, int
        ),
        filename_prefix=PurePosixPath(filename).stem,
        segment_id=_number(options, CONF_SEGMENT_ID, DEFAULT_SEGMENT_ID, 0, 31, int),
        transition_style=transition_style,
        transition_seconds=_number(options, CONF_TRANSITION_SECONDS, DEFAULT_TRANSITION_SECONDS, 0.1, 5.0),
        fade_to_black=bool(options.get(CONF_FADE_TO_BLACK, DEFAULT_FADE_TO_BLACK)),
        theme_fade_mode=fade_mode,
        black_pause=_number(options, CONF_BLACK_PAUSE, DEFAULT_BLACK_PAUSE, 0.0, 2.0),
        device_warmup_seconds=_number(options, CONF_DEVICE_WARMUP_DELAY, DEFAULT_DEVICE_WARMUP_DELAY, 0, 60, int),
        animated_artwork_enabled=bool(options.get(CONF_ANIMATED_ARTWORK, DEFAULT_ANIMATED_ARTWORK)),
        theme_light_entities=theme_lights,
        theme_color_mode=str(options.get(CONF_THEME_COLOR_MODE, DEFAULT_THEME_COLOR_MODE)),
        no_art_behavior=_choice(options, CONF_NO_ART_BEHAVIOR, DEFAULT_NO_ART_BEHAVIOR, NO_ART_BEHAVIORS),
        no_art_during_session_behavior=_choice(
            options, CONF_NO_ART_DURING_SESSION, DEFAULT_NO_ART_DURING_SESSION, NO_ART_DURING_SESSION_BEHAVIORS
        ),
        no_art_color=_no_art_color(options),
        no_art_brightness=_number(options, CONF_NO_ART_BRIGHTNESS, DEFAULT_NO_ART_BRIGHTNESS, 0, 100, int),
        online_artwork_lookup_enabled=bool(options.get(CONF_ONLINE_ARTWORK_LOOKUP, DEFAULT_ONLINE_ARTWORK_LOOKUP)),
        theme_light_transition=_number(
            options, CONF_THEME_LIGHT_TRANSITION, DEFAULT_THEME_LIGHT_TRANSITION, 0.0, 10.0
        ),
        theme_color_adjustments=_color_adjustments(options),
        end_grace_seconds=_number(options, CONF_END_GRACE, DEFAULT_END_GRACE, 0, 300, int),
        pause_behavior=_choice(options, CONF_PAUSE_BEHAVIOR, DEFAULT_PAUSE_BEHAVIOR, PAUSE_BEHAVIORS),
    )
