"""Room lights that take their colours from the artwork.

These methods belong to the session coordinator: they read its settings and
write its session journal, so they live in a mixin rather than a separate
object. Keeping them here keeps the playback loop in manager.py readable.
"""
from __future__ import annotations

import asyncio
import logging
import time
from copy import deepcopy
from datetime import datetime

import aiohttp
from homeassistant.exceptions import HomeAssistantError

from .error_utils import safe_error_text as _safe_error_text
from .image_processing import balance_color_spectrum, build_theme_colors, ensure_visible_color

_LOGGER = logging.getLogger(__package__ + ".manager")


class RoomLightsMixin:
    """Colour, fade, snapshot and restore the selected room lights."""

    def _expect_theme_power_on(self, entity_id: str) -> None:
        """Remember that we are switching this room light on ourselves."""
        self._theme_power_on_expected_until[entity_id] = time.monotonic() + 30

    def _consume_expected_theme_power_on(self, entity_id, old_state, new_state) -> bool:
        """True when an off→on change is the confirmation of our own command.

        Without this, every light the session switches on is treated like a
        device that just rebooted and is held back for the warm-up delay.
        """
        deadline = self._theme_power_on_expected_until.get(entity_id)
        if deadline is None:
            return False
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            self._theme_power_on_expected_until.pop(entity_id, None)
            return False
        if old_state is None or old_state.state == "on" or new_state.state != "on":
            return False
        self._theme_power_on_expected_until.pop(entity_id, None)
        return deadline >= time.monotonic()

    def _ensure_visible_color(self, rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        """Apply the configured low-light safeguard to a palette color."""
        return ensure_visible_color(rgb, self.prevent_dark_theme_colors)

    def _theme_light_transition_value(self) -> float | None:
        """Resolve whether theme-light commands use instant, timed, or device timing."""
        if self.theme_fade_mode == "instant":
            return 0
        if self.theme_fade_mode == "device_default":
            return None
        return self.theme_light_transition

    async def _async_fade_theme_lights_to_black(self) -> None:
        """Fade selected decorative lights to black before the next cover palette."""
        entity_ids = []
        for entity_id in self.theme_light_entities:
            state = self.hass.states.get(entity_id)
            if state is None or state.state != "on":
                continue
            entity_ids.append(entity_id)
        if not entity_ids:
            return
        service_data = {"entity_id": entity_ids, "rgb_color": [0, 0, 0]}
        transition = self._theme_light_transition_value()
        if transition is not None:
            service_data["transition"] = transition
        try:
            await asyncio.wait_for(
                self.hass.services.async_call("light", "turn_on", service_data, blocking=True),
                timeout=15,
            )
            if transition:
                await asyncio.sleep(transition)
        except Exception as err:  # noqa: BLE001 - decorative fade must not block matrix updates
            _LOGGER.debug("Could not fade theme lights to black for cover transition: %s", _safe_error_text(err))

    async def _async_update_theme_lights(
        self,
        palette: list[tuple[int, int, int]],
        key: object | None = None,
        *,
        turn_off: bool = False,
        preserve_color: bool = False,
        brightness_percent: int = 0,
        restore_saved_brightness: bool = False,
        restore_previously_on: bool = False,
    ) -> bool | None:
        """Apply album colors concurrently so one slow light cannot serialize the rest."""
        if not self.theme_light_entities or (not palette and not turn_off):
            return None

        deferred = (self._session_journal or {}).get("deferred_theme_restores", {})
        assigned_colors = (
            ([palette[0]] * len(self.theme_light_entities))
            if preserve_color and palette
            else build_theme_colors(palette, self.theme_color_mode, len(self.theme_light_entities))
            if palette and not turn_off else []
        )
        prepared: list[tuple[str, str, dict]] = []

        # Snapshot and persist each light before issuing any commands. This part is
        # deliberately serialized so the durable journal never races with itself;
        # device commands below run concurrently.
        for index, entity_id in enumerate(self.theme_light_entities):
            state = self.hass.states.get(entity_id)
            if entity_id in deferred:
                self._theme_light_results[entity_id] = {
                    "last_result": "restore_pending", "last_error": None,
                }
                continue
            if self._entity_in_recovery_cooldown(entity_id):
                self._theme_light_results[entity_id] = {
                    "last_result": "reconnecting_wait", "last_error": None,
                }
                continue
            if state is None or state.state in ("unknown", "unavailable"):
                self._theme_light_results[entity_id] = {
                    "last_result": "unavailable", "last_error": None,
                }
                continue
            if key is not None and self._theme_last_key.get(entity_id) == key:
                continue
            saved_state = self._theme_snapshots.get(entity_id, {})
            restore_previously_on_now = bool(
                restore_previously_on and saved_state.get("was_on")
            )
            if (
                not turn_off and state.state != "on" and not self.theme_lights_turn_on
                and not restore_previously_on_now
            ):
                self._theme_light_results[entity_id] = {
                    "last_result": "off_not_enabled", "last_error": None,
                }
                continue

            supported_modes = state.attributes.get("supported_color_modes")
            if not turn_off and supported_modes:
                color_modes = {str(mode) for mode in supported_modes}
                if not color_modes.intersection({"rgb", "hs", "xy", "rgbw", "rgbww"}):
                    self._theme_light_results[entity_id] = {
                        "last_result": "unsupported_color", "last_error": None,
                    }
                    _LOGGER.debug("Skipping theme light %s because it does not support color", entity_id)
                    continue

            service_name = "turn_off" if turn_off else "turn_on"
            service_data = {"entity_id": entity_id}
            if not turn_off:
                rgb = assigned_colors[index % len(assigned_colors)]
                if not preserve_color:
                    rgb = balance_color_spectrum(rgb, self.balance_theme_spectrum)
                    rgb = self._ensure_visible_color(rgb)
                service_data["rgb_color"] = [int(rgb[0]), int(rgb[1]), int(rgb[2])]
                if brightness_percent:
                    service_data["brightness"] = max(1, min(255, round(brightness_percent * 255 / 100)))
                elif restore_saved_brightness or state.state != "on":
                    if saved_state.get("brightness") is not None:
                        service_data["brightness"] = int(saved_state["brightness"])
            transition = self._theme_light_transition_value()
            if transition is not None:
                service_data["transition"] = transition

            if self._session_active and entity_id not in self._theme_snapshots:
                self._theme_snapshots[entity_id] = self._snapshot_theme_light(state)
                if not await self._async_refresh_session_journal():
                    self._theme_snapshots.pop(entity_id, None)
                    continue
            if entity_id not in self._theme_lights_touched:
                self._theme_lights_touched.add(entity_id)
                if self._session_journal is None:
                    persisted = await self._async_refresh_session_journal()
                else:
                    self._session_journal["theme_restore_pending"] = sorted(self._theme_lights_touched)
                    persisted = await self._async_persist_session_journal()
                if not persisted:
                    self._theme_lights_touched.discard(entity_id)
                    if self._session_journal is not None:
                        self._session_journal["theme_restore_pending"] = sorted(self._theme_lights_touched)
                    continue
            prepared.append((entity_id, service_name, service_data))

        async def apply_one(
            entity_id: str, service_name: str, service_data: dict
        ) -> tuple[str, bool, str | None]:
            # Saving other lights' snapshots can take time. Respect a power-off
            # or reconnect observed since this command was prepared.
            state = self.hass.states.get(entity_id)
            if self._stopping or self.manual_override:
                return entity_id, False, None
            if state is None or state.state in {"unknown", "unavailable"}:
                self._theme_light_results[entity_id] = {
                    "last_result": "unavailable", "last_error": None,
                }
                return entity_id, False, None
            if self._entity_in_recovery_cooldown(entity_id):
                self._theme_light_results[entity_id] = {
                    "last_result": "reconnecting_wait", "last_error": None,
                }
                return entity_id, False, None
            if (
                service_name == "turn_on" and state.state != "on"
                and not self.theme_lights_turn_on
                and not (restore_previously_on and self._theme_snapshots.get(entity_id, {}).get("was_on"))
            ):
                self._theme_light_results[entity_id] = {
                    "last_result": "off_not_enabled", "last_error": None,
                }
                return entity_id, False, None
            if service_name == "turn_on" and state.state != "on":
                self._expect_theme_power_on(entity_id)
            try:
                # A broken cloud/local light integration must not hang the session
                # lock forever. Other selected lights are commanded concurrently.
                await asyncio.wait_for(
                    self.hass.services.async_call("light", service_name, service_data, blocking=True),
                    timeout=15,
                )
                return entity_id, True, None
            except Exception as err:  # noqa: BLE001 - isolate each light failure
                return entity_id, False, _safe_error_text(err)

        results = await asyncio.gather(
            *(apply_one(entity_id, service_name, data)
              for entity_id, service_name, data in prepared),
            return_exceptions=True,
        )
        updated = 0
        failed = False
        for result in results:
            if isinstance(result, Exception):
                # apply_one catches ordinary exceptions, but still guard this edge.
                _LOGGER.warning("Unexpected error applying album-art theme lighting", exc_info=True)
                failed = True
                continue
            entity_id, success, error = result
            if success:
                updated += 1
                if key is not None:
                    self._theme_last_key[entity_id] = key
                self._theme_light_results[entity_id] = {
                    "last_result": "turned_off" if turn_off else "updated",
                    "last_error": None,
                    "last_updated_at": datetime.now().astimezone().isoformat(),
                }
            elif error is not None:
                failed = True
                self._theme_light_results[entity_id] = {
                    "last_result": "error", "last_error": error,
                }
                _LOGGER.warning("Could not set album-art theme color on %s: %s", entity_id, error)

        if failed:
            self._schedule_failure_retry()
        if updated:
            _LOGGER.debug("Updated %d theme lights from the album-art palette", updated)
        return not failed

    async def _async_restore_one_theme_light(self, entity_id: str, snapshot: dict) -> bool:
        """Restore one theme light; report failure so its snapshot can be retried."""
        state = self.hass.states.get(entity_id)
        if (
            self._entity_in_recovery_cooldown(entity_id)
            or state is None or state.state in ("unknown", "unavailable")
        ):
            return False
        if snapshot.get("_pending_end_behavior") == "turn_off_all":
            try:
                await asyncio.wait_for(
                    self.hass.services.async_call(
                        "light", "turn_off", {"entity_id": entity_id}, blocking=True
                    ),
                    timeout=15,
                )
                return True
            except Exception:  # noqa: BLE001 - keep the durable off action for retry
                _LOGGER.warning("Could not turn off theme light %s", entity_id, exc_info=True)
                return False
        service_data = {"entity_id": entity_id}
        transition = self._theme_light_transition_value()
        if transition is not None:
            service_data["transition"] = transition
        if snapshot.get("was_on"):
            restore_keys = [
                "effect", "rgb_color", "hs_color", "xy_color", "rgbw_color",
                "rgbww_color", "color_temp_kelvin", "color_temp", "white",
            ]
            if snapshot.get("_restore_brightness", self.restore_theme_brightness):
                restore_keys.append("brightness")
            for key in restore_keys:
                if key in snapshot:
                    service_data[key] = snapshot[key]
            domain_service = "turn_on"
            if state.state != "on":
                self._expect_theme_power_on(entity_id)
        else:
            domain_service = "turn_off"
        try:
            await asyncio.wait_for(
                self.hass.services.async_call("light", domain_service, service_data, blocking=True),
                timeout=15,
            )
        except (HomeAssistantError, ValueError, TypeError, aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.warning("Could not restore theme light %s: %s", entity_id, _safe_error_text(err))
            return False
        except Exception:  # noqa: BLE001 - keep a failed light in the recovery journal
            _LOGGER.warning("Unexpected error restoring theme light %s", entity_id, exc_info=True)
            return False
        # A bulb reports its new state a moment after the call returns. If
        # playback resumes right away (typically after a restart mid-song), the
        # next session must keep this original state rather than snapshotting
        # the still-lit light it sees in Home Assistant.
        self._restored_theme_snapshots[entity_id] = (
            time.monotonic(),
            {key: deepcopy(value) for key, value in snapshot.items() if not key.startswith("_")},
        )
        return True

    @staticmethod
    def _snapshot_theme_light(state) -> dict:
        """Capture on/off state, brightness, effect, and the current color."""
        attributes = state.attributes
        snapshot = {"was_on": state.state == "on"}
        if attributes.get("brightness") is not None:
            snapshot["brightness"] = attributes["brightness"]

        effect = attributes.get("effect")
        if effect and str(effect).strip().lower() not in ("none", "off"):
            snapshot["effect"] = effect
            return snapshot

        mode_to_attribute = {
            "rgb": "rgb_color",
            "hs": "hs_color",
            "xy": "xy_color",
            "rgbw": "rgbw_color",
            "rgbww": "rgbww_color",
            "color_temp": "color_temp",
            "color_temp_kelvin": "color_temp_kelvin",
            "white": "white",
        }
        color_mode = attributes.get("color_mode")
        preferred = mode_to_attribute.get(str(color_mode))
        if preferred and attributes.get(preferred) is not None:
            snapshot[preferred] = attributes[preferred]
        else:
            # Some integrations omit color_mode; choose one reported color value.
            for attribute in (
                "rgb_color", "hs_color", "xy_color", "rgbw_color", "rgbww_color",
                "color_temp_kelvin", "color_temp", "white",
            ):
                if attributes.get(attribute) is not None:
                    snapshot[attribute] = attributes[attribute]
                    break
        return snapshot

    async def _async_restore_theme_lights(self) -> None:
        """Restore touched lights concurrently, retaining failed restores for retry."""
        if not self._theme_lights_touched:
            return
        entities = list(self._theme_lights_touched)

        async def restore_one(entity_id: str) -> tuple[str, bool]:
            snapshot = self._theme_snapshots.get(entity_id)
            if snapshot is None:
                # Without an original snapshot there is no safe value to restore.
                return entity_id, True
            return entity_id, await self._async_restore_one_theme_light(entity_id, snapshot)

        results = await asyncio.gather(*(restore_one(entity_id) for entity_id in entities))
        for entity_id, restored in results:
            if restored:
                self._theme_lights_touched.discard(entity_id)
                self._theme_snapshots.pop(entity_id, None)

        if self._session_journal is not None:
            self._session_journal["theme_snapshots"] = deepcopy(self._theme_snapshots)
            self._session_journal["theme_restore_pending"] = sorted(self._theme_lights_touched)
            await self._async_persist_session_journal()
        if not self._theme_lights_touched:
            self._theme_snapshots.clear()
