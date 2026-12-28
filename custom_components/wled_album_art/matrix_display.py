"""The WLED matrix that shows the artwork.

Like room_lights.py, these methods are part of the session coordinator and
share its state; they are kept here so manager.py reads as the playback loop.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from copy import deepcopy
from datetime import datetime
from functools import partial
from math import ceil

import aiohttp

from .artwork_models import StatusKind
from .const import TRANSITION_BLEND_STYLES
from .error_utils import safe_error_text as _safe_error_text
from .image_processing import prepare_image
from .matrix_control import MatrixOutput
from .transitions import choose_transition_style
from .wled_client import WLEDClient

_LOGGER = logging.getLogger(__package__ + ".manager")

class MatrixDisplayMixin:
    """Snapshot, draw on, power and restore the configured WLED matrix."""

    @staticmethod
    def _set_matrix_override_restore(snapshot: dict, enabled: bool) -> None:
        """Make a temporary matrix-off choice survive session restoration."""
        if enabled:
            if not snapshot.pop("_matrix_override_disabled", False):
                return
            previous_behavior = snapshot.pop("_matrix_override_previous_behavior", None)
            if previous_behavior is None:
                snapshot.pop("_pending_end_behavior", None)
            else:
                snapshot["_pending_end_behavior"] = previous_behavior
            return

        if not snapshot.get("_matrix_override_disabled"):
            snapshot["_matrix_override_previous_behavior"] = snapshot.get(
                "_pending_end_behavior"
            )
            snapshot["_matrix_override_disabled"] = True
        snapshot["_pending_end_behavior"] = "turn_off_matrix"

    async def _async_apply_matrix_output_override(self, enabled: bool) -> None:
        """Power down the matrix on opt-out and preserve that choice through recovery."""
        journal = self._session_journal
        if journal is not None:
            for snapshots_key in ("matrix_snapshots", "deferred_matrix_restores"):
                snapshots = journal.setdefault(snapshots_key, {})
                for snapshot in snapshots.values():
                    if isinstance(snapshot, dict):
                        self._set_matrix_override_restore(snapshot, enabled)
            for output in self.matrix_outputs:
                if output.snapshot is not None:
                    self._set_matrix_override_restore(output.snapshot, enabled)
            if not await self._async_persist_session_journal():
                _LOGGER.error(
                    "Matrix override changed, but its restoration choice could not be saved"
                )

        for output in self.matrix_outputs:
            output.invalidate_display()
            if not enabled:
                output.temporary_fallback_off = False
                output.power_on_expected_until = None

        if enabled:
            if self._session_active:
                self._set_status("Matrix artwork enabled", kind=StatusKind.DONE)
            else:
                self._publish_status()
            return

        failures, _waiting = await self._async_power_off_matrix_outputs(force=True)
        self._set_matrix_wait_status(
            "; matrix power-off failed — see diagnostics" if failures else "",
            "; ".join(failures) if failures else None,
        )

    async def _async_power_off_matrix_outputs(
        self, *, force: bool
    ) -> tuple[list[str], list[str]]:
        """Power off enabled WLED entities and retain failures for diagnosis/retry."""
        failures: list[str] = []
        waiting: list[str] = []

        async def turn_off(
            output: MatrixOutput,
        ) -> tuple[MatrixOutput, str | None, bool]:
            output.invalidate_display()
            output.temporary_fallback_off = False
            output.power_on_expected_until = None
            state = self.hass.states.get(output.entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                return output, None, True
            # The entity state can lag the physical WLED state. An explicit user
            # request must still reach the device even when HA currently says off.
            if not force and state.state == "off":
                return output, None, False
            try:
                await output.wled.async_post_state({"on": False})
                return output, None, False
            except Exception as err:  # noqa: BLE001 - isolate each selected matrix
                return output, _safe_error_text(err), False

        results = await asyncio.gather(
            *(turn_off(output) for output in self.matrix_outputs),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                error = _safe_error_text(result)
                failures.append(error)
                _LOGGER.warning(
                    "Could not turn off a matrix for the output override: %s", error
                )
                continue
            output, error, is_waiting = result
            if is_waiting:
                output.last_result = "override_off_waiting_reconnect"
                output.last_error = None
                waiting.append(output.entity_id)
                continue
            if error:
                failures.append(f"{output.entity_id}: {error}")
                output.last_error = error
                output.last_result = "override_off_failed"
                _LOGGER.warning("Could not turn off matrix %s: %s", output.entity_id, error)
            else:
                output.last_error = None
                output.last_result = "disabled_by_user"
        return failures, waiting

    def _note_matrix_state_change(self, entity_id: str, old_state, new_state) -> bool:
        """Invalidate display assumptions and identify our own power-on confirmation."""
        output = next((item for item in self.matrix_outputs if item.entity_id == entity_id), None)
        if output is None:
            return False
        old_value = old_state.state if old_state is not None else None
        new_value = new_state.state if new_state is not None else None
        expected_power_on = False
        if new_value in {None, "unknown", "unavailable"} or old_value in {None, "unknown", "unavailable"}:
            output.invalidate_display(forget_upload=True)
            # A real reconnect still needs the configured device warm-up.
            output.power_on_expected_until = None
        elif new_value != "on":
            output.invalidate_display()
        if old_value != "on" and new_value == "on":
            expected_power_on = output.consume_expected_power_on(time.monotonic())
            if not expected_power_on:
                # A later manual off must not inherit our earlier fallback.
                output.temporary_fallback_off = False
                output.invalidate_display()
        if old_state is not None and new_state is not None:
            old_effect = old_state.attributes.get("effect")
            new_effect = new_state.attributes.get("effect")
            if old_effect != new_effect and str(new_effect or "").casefold() != "image":
                output.invalidate_display()
        return expected_power_on

    def _ready_matrix_outputs(self) -> list[MatrixOutput]:
        """Return configured outputs that can receive a matrix update now."""
        ready: list[MatrixOutput] = []
        deferred = (self._session_journal or {}).get("deferred_matrix_restores", {})
        for output in self.matrix_outputs:
            state = self.hass.states.get(output.entity_id)
            if self._entity_in_recovery_cooldown(output.entity_id):
                output.last_result = "reconnecting_wait"
                continue
            if output.entity_id in deferred:
                output.last_result = "restore_pending"
                continue
            if state is None or state.state in ("unknown", "unavailable"):
                # Re-send the current cover when the WLED entity returns.
                output.invalidate_display(forget_upload=True)
                output.last_result = "unavailable"
                continue
            if (
                state.state != "on" and not output.matrix_turn_on
                and not output.can_restore_fallback_power
            ):
                output.last_result = "off_not_allowed_to_turn_on"
                continue
            ready.append(output)
        return ready

    def _set_matrix_wait_status(self, note: str = "", error: str | None = None) -> None:
        turned_off = (
            self.matrix_enabled and not self.matrix_output_enabled and not self.manual_override
            and not (self._startup_output_errors and not self.matrix_outputs)
        )
        self._set_status(
            self._matrix_wait_status() + note, error,
            kind=StatusKind.DONE if turned_off else StatusKind.OTHER,
        )

    def _matrix_wait_status(self) -> str:
        """Explain why none of the selected WLED outputs can be updated."""
        if self.manual_override:
            return "Manual override — automatic control paused"
        if self.matrix_enabled and self._startup_output_errors and not self.matrix_outputs:
            return "WLED target configuration error — see diagnostics"
        if self.matrix_enabled and not self.matrix_output_enabled:
            if any(output.last_result == "override_off_failed" for output in self.matrix_outputs):
                return "Matrix artwork off — matrix power-off failed; see diagnostics"
            if any(
                output.last_result == "override_off_waiting_reconnect"
                for output in self.matrix_outputs
            ):
                return "Matrix artwork off — waiting for WLED to reconnect"
            return (
                "Matrix artwork off — room lights continue"
                if self.theme_light_entities else "Matrix artwork off"
            )
        states = [self.hass.states.get(output.entity_id) for output in self.matrix_outputs]
        deferred = (self._session_journal or {}).get("deferred_matrix_restores", {})
        available_entities = {
            output.entity_id for output, state in zip(self.matrix_outputs, states)
            if state is not None and state.state not in ("unknown", "unavailable")
        }
        waiting_restore = sorted(available_entities.intersection(deferred))
        if waiting_restore and not available_entities.difference(deferred):
            return "Waiting for saved state restoration on " + ", ".join(waiting_restore)
        if not states or all(state is None or state.state in ("unknown", "unavailable") for state in states):
            return "WLED unavailable — waiting to update matrix"
        warmup_remaining = [
            max(1, ceil(self._device_ready_after[output.entity_id] - time.monotonic()))
            for output in self.matrix_outputs
            if output.entity_id in available_entities
            and output.entity_id not in deferred
            and self._entity_in_recovery_cooldown(output.entity_id)
        ]
        if warmup_remaining:
            return f"Matrix warming up — {min(warmup_remaining)}s remaining"
        if any(
            state is not None and state.state not in ("on", "unknown", "unavailable")
            and (
                output.last_result == "off_not_allowed_to_turn_on"
                or (not output.matrix_turn_on and not output.can_restore_fallback_power)
            )
            for output, state in zip(self.matrix_outputs, states)
        ):
            return "Matrix is off — theme lights continue" if self.theme_light_entities else "Matrix is off — album art output skipped"
        if any(output.last_result == "snapshot_failed" for output in self.matrix_outputs):
            return "Could not save matrix state — artwork output skipped; see diagnostics"
        return "Matrix update pending — check output diagnostics"

    def _reset_matrix_session_state(self, preserve_visible_art: bool = False) -> None:
        """Clear snapshots and optionally retain metadata for a kept cover."""
        self._theme_last_key.clear()
        for output in self.matrix_outputs:
            output.snapshot = None
            output.last_matrix_key = None
            output.temporary_fallback_off = False
            output.power_on_expected_until = None
            if not preserve_visible_art:
                output.invalidate_display()
                output.last_filename = None
                output.last_art_fingerprint = None
                output.uploaded_fingerprint = None
        self._last_filename = self.matrix_outputs[0].last_filename if self.matrix_outputs else None

    async def _async_update_matrix_output(
        self, output: MatrixOutput, image_bytes: bytes, key: tuple, force: bool,
        *, allow_paused: bool = False,
    ) -> str:
        """Prepare, upload, activate, and clean up the artwork on one matrix."""
        if output.snapshot is None:
            output.last_result = "snapshot_failed"
            output.last_error = output.snapshot_error or "Could not save the original matrix state"
            return "skipped"

        def matrix_ready_to_activate() -> bool:
            """Recheck physical state after work that can outlast a user action."""
            if self._stopping or self.manual_override or not self.matrix_output_enabled:
                return False
            current_state = self.hass.states.get(output.entity_id)
            if current_state is None or current_state.state in {"unknown", "unavailable"}:
                output.invalidate_display(forget_upload=True)
                output.last_result = "unavailable"
                return False
            if self._entity_in_recovery_cooldown(output.entity_id):
                output.invalidate_display(forget_upload=True)
                output.last_result = "reconnecting_wait"
                return False
            if current_state.state != "on" and (
                allow_paused or (not output.matrix_turn_on and not output.can_restore_fallback_power)
            ):
                output.invalidate_display()
                output.last_result = "off_not_allowed_to_turn_on"
                return False
            return True

        if not matrix_ready_to_activate():
            return "skipped"
        target_state = self.hass.states.get(output.entity_id)
        if not self._candidate_is_current(key, allow_paused=allow_paused):
            return "stale"

        _frame_png, gif_bytes = await self.hass.async_add_executor_job(
            prepare_image,
            image_bytes,
            output.width,
            output.height,
            output.image_fit,
            output.image_zoom,
            output.image_crop_position,
            output.image_blur_strength,
            output.image_background_brightness,
            self.animated_artwork_enabled,
        )
        if not matrix_ready_to_activate():
            return "skipped"
        # A user may have switched the display off during image preparation.
        target_state = self.hass.states.get(output.entity_id)
        # Include all animation frames in identity; two animated covers can share
        # a first frame while differing later in the sequence.
        art_fingerprint = hashlib.sha256(gif_bytes).hexdigest()
        if (
            not force and output.display_valid and target_state.state == "on"
            and art_fingerprint == output.last_art_fingerprint
        ):
            output.last_matrix_key = key
            output.last_result = "unchanged"
            output.last_error = None
            return "unchanged"

        filename = self._filename_for(gif_bytes, output)
        snapshot_segment = (output.snapshot or {}).get("segment", {})
        preserved_image = snapshot_segment.get("n") if isinstance(snapshot_segment, dict) else None
        preserve = [preserved_image] if preserved_image else None
        if output.uploaded_fingerprint != art_fingerprint:
            await output.wled.async_unlock_if_needed()
            await output.wled.async_upload_gif_checked(gif_bytes, filename, preserve)
            output.uploaded_fingerprint = art_fingerprint
        if not self._candidate_is_current(key, allow_paused=allow_paused):
            _LOGGER.debug("Discarding uploaded artwork for %s because the source changed", output.entity_id)
            output.last_result = "stale"
            return "stale"
        if not matrix_ready_to_activate():
            return "skipped"

        output.invalidate_display()
        chosen_transition = "fade" if output.fade_to_black else self._choose_transition_style(output)
        restore_fallback_brightness = bool(
            key[0] == "track"
            and self._last_key is not None
            and self._last_key[0] == "no_art"
            and self.no_art_brightness > 0
            and output.snapshot.get("on")
            and output.snapshot.get("bri") is not None
        )
        restored_brightness = output.snapshot.get("bri") if restore_fallback_brightness else None

        target_state = self.hass.states.get(output.entity_id)
        fade_through_black = bool(
            output.fade_to_black and target_state is not None and target_state.state == "on"
            and not output.temporary_fallback_off
        )
        try:
            if fade_through_black:
                await output.wled.async_activate_solid_black(output.transition_seconds)
                await asyncio.sleep(output.transition_seconds + output.black_pause)
                if not self._candidate_is_current(key, allow_paused=allow_paused):
                    output.last_result = "stale"
                    return "stale"
                if not matrix_ready_to_activate():
                    return "skipped"
                chosen_transition = "fade"
            # An off matrix is already black. Load its image and power it on in
            # one request, avoiding an empty Solid-effect interval on recovery.
            target_state = self.hass.states.get(output.entity_id)
            if output.temporary_fallback_off or (target_state is not None and target_state.state != "on"):
                output.expect_power_on(time.monotonic())
            await output.wled.async_activate_image(
                filename, chosen_transition, output.transition_seconds,
                brightness=restored_brightness,
            )
        except Exception:
            output.power_on_expected_until = None
            raise

        output.last_filename = filename
        output.last_art_fingerprint = art_fingerprint
        output.display_valid = True
        output.temporary_fallback_off = False
        output.last_matrix_key = key
        output.last_updated_at = datetime.now().astimezone().isoformat()
        output.last_result = "updated"
        output.last_error = None
        output.snapshot_error = None
        if (output.fade_to_black or chosen_transition != "instant") and output.transition_seconds > 0:
            await asyncio.sleep(output.transition_seconds + 0.15)
        await output.wled.async_cleanup_old_images(filename, preserve_filenames=preserve)
        return "updated"

    def _output_for_saved_target(self, entity_id: str, snapshot: dict) -> MatrixOutput:
        """Build a temporary client for restoring a previously selected matrix.

        This matters when a user changes the target in Configure after a session
        failed to restore. The previous target's saved state must not be orphaned.
        """
        segment = snapshot.get("segment", {})
        segment_id = int(segment.get("id", self.segment_id)) if isinstance(segment, dict) else self.segment_id
        target_url = self._resolve_wled_url(entity_id)
        client = WLEDClient(
            self.session, target_url, str(snapshot.get("pin", self.pin) or ""),
            segment_id, f"{self.filename_prefix}_{entity_id.split('.')[-1]}",
            url_resolver=partial(self._resolve_wled_url, entity_id),
        )
        return MatrixOutput(
            entity_id=entity_id,
            wled=client,
            width=self.width,
            height=self.height,
            auto_detect_size=False,
            image_fit=self.image_fit,
            image_crop_position=self.image_crop_position,
            image_zoom=self.image_zoom,
            image_blur_strength=self.image_blur_strength,
            image_background_brightness=self.image_background_brightness,
            filename_prefix=client.filename_prefix,
            segment_id=segment_id,
            transition_style=self.transition_style,
            transition_seconds=self.transition_seconds,
            fade_to_black=False,
            black_pause=self.black_pause,
            matrix_turn_on=self.matrix_turn_on,
            snapshot=deepcopy(snapshot),
        )

    async def _async_attempt_matrix_restore(
        self, entity_id: str, snapshot: dict
    ) -> tuple[str, MatrixOutput | None, str | None]:
        """Attempt one restore independently, retaining snapshots on all failures."""
        if self._entity_in_recovery_cooldown(entity_id):
            return "pending", None, None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return "pending", None, None
        output: MatrixOutput | None = None
        try:
            output = next((item for item in self.matrix_outputs if item.entity_id == entity_id), None)
            saved_pin = str(snapshot.get("pin", self.pin) or "")
            if output is None or getattr(output.wled, "pin", saved_pin) != saved_pin:
                output = self._output_for_saved_target(entity_id, snapshot)
            output.snapshot = deepcopy(snapshot)
            pending_behavior = snapshot.get("_pending_end_behavior")
            if pending_behavior == "black":
                await output.wled.async_activate_solid_black(output.transition_seconds)
                await asyncio.sleep(max(0.1, output.transition_seconds) + 0.05)
            elif pending_behavior == "turn_off_matrix":
                await output.wled.async_post_state({"on": False})
            else:
                await self._async_restore_wled_state(output)
            return "restored", output, None
        except Exception as err:  # noqa: BLE001 - keep the saved state for another attempt
            return "failed", output, _safe_error_text(err)

    async def _async_read_matrix_snapshot(self, output: MatrixOutput) -> dict:
        """Read the restorable WLED state without changing manager session data."""
        state = await output.wled.async_get_state()
        segment = next(
            (item for item in state.get("seg", [])
             if isinstance(item, dict) and int(item.get("id", -1)) == output.segment_id),
            None,
        )
        if segment is None:
            raise RuntimeError(
                f"WLED segment {output.segment_id} was not found on {output.entity_id}; "
                "refusing to modify this matrix"
            )
        accepted_segment_keys = (
            "id", "start", "stop", "grp", "spc", "of", "on", "frz",
            "bri", "cct", "col", "fx", "sx", "ix", "pal", "sel",
            "rev", "mi", "o1", "o2", "o3", "si", "m12", "n",
        )
        segment_snapshot = {
            key: deepcopy(segment[key]) for key in accepted_segment_keys if key in segment
        }
        return {
            "on": state.get("on"),
            "bri": state.get("bri"),
            "pin": self.pin,
            "bs": state.get("bs"),
            "ps": state.get("ps"),
            "segment": segment_snapshot,
        }

    async def _async_snapshot_matrix_output(self, output: MatrixOutput) -> bool:
        """Capture one matrix's current state, protecting it if the read fails."""
        try:
            output.snapshot = await self._async_read_matrix_snapshot(output)
            output.snapshot_error = None
            output.last_error = None
            output.last_result = "ready"
            return True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, RuntimeError, OSError) as err:
            output.snapshot = None
            output.snapshot_error = _safe_error_text(err)
            output.last_error = output.snapshot_error
            output.last_result = "snapshot_failed"
            _LOGGER.warning("Could not snapshot WLED state for %s: %s", output.entity_id, _safe_error_text(err))
            return False

    async def _async_restore_wled_state(self, output: MatrixOutput | None = None) -> None:
        """Restore a matrix's saved segment/device brightness and power state."""
        output = output or (self.matrix_outputs[0] if self.matrix_outputs else None)
        if output is None:
            return
        snapshot = output.snapshot
        if not snapshot:
            return
        payload = {"tt": max(1, int(round(max(0.1, output.transition_seconds) * 10)))}
        payload["bs"] = snapshot.get("bs", TRANSITION_BLEND_STYLES["fade"])
        if snapshot.get("on") is not None:
            payload["on"] = snapshot["on"]
        if snapshot.get("bri") is not None:
            payload["bri"] = snapshot["bri"]
        # The preset ID is part of the pre-session WLED state. Restore it too;
        # otherwise a previously active preset can be left deselected after the
        # Image effect has replaced it. WLED uses -1 for no active preset.
        if snapshot.get("ps") is not None:
            payload["ps"] = snapshot["ps"]
        if snapshot.get("segment"):
            payload["seg"] = [snapshot["segment"]]
        await output.wled.async_post_state(payload)

    async def _async_detect_resolution(self, output: MatrixOutput | None = None) -> None:
        """Auto-detect dimensions independently without serial network timeouts."""
        if output is None:
            await asyncio.gather(
                *(self._async_detect_resolution(item) for item in self.matrix_outputs),
                return_exceptions=True,
            )
            return

        item = output
        if (
            not self.matrix_enabled or not item.auto_detect_size or item.resolution_detected
            or self._entity_in_recovery_cooldown(item.entity_id)
        ):
            return
        entity_state = self.hass.states.get(item.entity_id)
        if entity_state is None or entity_state.state in ("unknown", "unavailable"):
            return
        try:
            info = await item.wled.async_get_info()
            matrix = (info.get("leds") or {}).get("matrix") or {}
            width = int(matrix.get("w", 0))
            height = int(matrix.get("h", 0))
            if 1 <= width <= 128 and 1 <= height <= 128:
                if (width, height) != (item.width, item.height):
                    _LOGGER.info("Detected WLED matrix dimensions for %s: %sx%s", item.entity_id, width, height)
                item.width, item.height = width, height
                item.resolution_detected = True
                item.resolution_source = "wled_auto_detected"
                if self.matrix_outputs and item is self.matrix_outputs[0]:
                    self.width, self.height = width, height
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, RuntimeError) as err:
            _LOGGER.debug("Could not auto-detect size for %s; using manual dimensions: %s", item.entity_id, err)

    def _filename_for(self, data: bytes, output: MatrixOutput | None = None) -> str:
        """Return a stable content-addressed filename for one matrix's prepared GIF."""
        digest = hashlib.sha256(data).hexdigest()[:12]
        prefix = output.filename_prefix if output else self.filename_prefix
        return f"{prefix}_{digest}.gif"

    def _choose_transition_style(self, output: MatrixOutput) -> str:
        """Resolve shuffle while avoiding an immediate repeat on each matrix."""
        chosen = choose_transition_style(output.transition_style, output.last_transition_style)
        if output.transition_style == "shuffle":
            output.last_transition_style = chosen
        return chosen
