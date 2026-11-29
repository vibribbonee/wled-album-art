"""Shared pieces for every Music Artwork Lighting entity."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


def device_info(entry: ConfigEntry) -> DeviceInfo:
    """All of an entry's entities belong to one device named after the entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Music Artwork Lighting",
        model="Home Assistant custom integration",
    )
