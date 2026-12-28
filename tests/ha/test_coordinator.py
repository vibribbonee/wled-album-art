"""Coordinator behavior that needs Home Assistant's event loop and state machine."""
from __future__ import annotations

import asyncio
from unittest.mock import PropertyMock, patch

from datetime import timedelta

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.wled_album_art.const import DOMAIN
from custom_components.wled_album_art.online_artwork import OnlineArtworkLookup

SOURCE = "media_player.living_room"
ROOM_LIGHT = "light.room"


def _entry(**options) -> MockConfigEntry:
    """A room-lights-only entry, so no WLED device is needed."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=f"Music lighting → {SOURCE}",
        data={"source_entity": SOURCE, "target_entity": ""},
        options={
            "source_entities": [SOURCE],
            "target_entity": "",
            "theme_light_entities": [ROOM_LIGHT],
            "source_stabilization": 0.3,
            "online_artwork_lookup": True,
            "artwork_provider_priority": "musicbrainz_first",
            **options,
        },
    )


async def _setup(hass, entry):
    hass.states.async_set(ROOM_LIGHT, "on", {"rgb_color": [255, 255, 255], "brightness": 128})
    hass.states.async_set(SOURCE, "idle")
    async_mock_service(hass, "light", "turn_on")
    async_mock_service(hass, "light", "turn_off")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return hass.data[DOMAIN][entry.entry_id]


async def _settle(hass, seconds: float = 3) -> None:
    """Fire the coordinator's debounce timers and wait for its tasks."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


def _play_without_artwork(hass):
    hass.states.async_set(SOURCE, "playing", {
        "media_title": "Musician",
        "media_artist": "Porter Robinson",
        "media_album_name": "Nurture",
        "media_content_type": "music",
    })


async def test_setup_and_unload_without_any_reachable_device(hass):
    entry = _entry()
    manager = await _setup(hass, entry)
    assert manager.status
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_slow_cover_search_does_not_hold_the_playback_lock(hass):
    entry = _entry()
    manager = await _setup(hass, entry)
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_lookup(self, title, artist, album=None, *, on_request=None):
        started.set()
        await release.wait()
        return None

    with patch.object(OnlineArtworkLookup, "async_lookup", slow_lookup):
        _play_without_artwork(hass)
        await asyncio.wait_for(started.wait(), 5)
        # The search is still running, but the coordinator is free for
        # refresh, playback-end, and unload work.
        await asyncio.sleep(0)
        assert not manager._lock.locked()
        assert "Searching online" in manager.status
        task = manager._missing_cover_task
        assert task is not None and not task.done()

        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert manager._missing_cover_task is None

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_cancels_a_running_cover_search(hass):
    entry = _entry()
    manager = await _setup(hass, entry)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def never_finishes(self, title, artist, album=None, *, on_request=None):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch.object(OnlineArtworkLookup, "async_lookup", never_finishes):
        _play_without_artwork(hass)
        await asyncio.wait_for(started.wait(), 5)
        assert await asyncio.wait_for(hass.config_entries.async_unload(entry.entry_id), 5)
        await asyncio.wait_for(cancelled.wait(), 5)
    assert manager._stopping


async def test_completed_search_is_used_without_another_request(hass):
    """Only the network step is faked; caching and scheduling are real."""
    entry = _entry()
    manager = await _setup(hass, entry)
    calls = 0

    async def no_cover(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return None

    with patch.object(OnlineArtworkLookup, "_async_musicbrainz_cover", no_cover):
        _play_without_artwork(hass)
        await _settle(hass)
        searched = calls
        assert searched >= 1
        # Position/volume churn and repeated updates reuse the remembered miss.
        hass.states.async_set(SOURCE, "playing", {
            **hass.states.get(SOURCE).attributes, "media_position": 12,
        })
        await _settle(hass)
        await manager.async_update(force=True)
        await _settle(hass)
    assert calls == searched
    assert manager._missing_cover_task is None
    assert "Searching online" not in manager.status
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dashboard_option_changes_apply_live_without_reloading(hass):
    entry = _entry(online_artwork_lookup=False)
    manager = await _setup(hass, entry)
    assert manager.theme_lights_turn_on
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "auto_power_mode": "none", "end_grace_seconds": 9999,
        "pause_behavior": "hold",
    })
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data[DOMAIN][entry.entry_id] is manager, "a live option must not reload the entry"
    assert not manager.theme_lights_turn_on
    assert manager.auto_power_mode == "none"
    assert manager.end_grace_seconds == 300
    assert manager.pause_behavior == "hold"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_rejected_api_key_is_shown_under_repairs_until_it_works(hass):
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(online_artwork_lookup=True)
    manager = await _setup(hass, entry)
    issue_id = f"rejected_api_key_{entry.entry_id}_lastfm"
    registry = ir.async_get(hass)
    with patch.object(type(manager), "_rejected_api_keys", return_value={"Last.fm"}):
        manager._set_status("Waiting for playback")
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["service"] == "Last.fm"

    with patch.object(type(manager), "_rejected_api_keys", return_value=set()):
        manager._set_status("Waiting for playback")
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_what_a_status_means_does_not_depend_on_its_wording(hass):
    from custom_components.wled_album_art.artwork_models import StatusKind

    entry = _entry(online_artwork_lookup=True)
    manager = await _setup(hass, entry)
    manager._last_source_entity = "media_player.speaker"
    with patch.object(
        type(manager._online_artwork_lookup), "failure_summary",
        new_callable=PropertyMock, return_value="No match",
    ):
        manager._set_status("anything", "it broke", kind=StatusKind.NO_COVER)
        assert manager.status == "anything — No match"
        manager._publish_status()
        assert manager.status == "anything — No match", "telling the entities adds nothing"
        assert manager._last_error == "it broke"

        manager._set_status("Playing — said by an error", kind=StatusKind.OTHER)
        assert manager.status == "Playing — said by an error"
        assert manager._last_error == "it broke"

        manager._set_status("lamp only", kind=StatusKind.PLAYING_NO_COVER)
        assert manager.status.startswith("Playing on ")
        assert manager.status.endswith(" — lamp only — No match")
        assert manager._last_error is None
    assert await hass.config_entries.async_unload(entry.entry_id)
