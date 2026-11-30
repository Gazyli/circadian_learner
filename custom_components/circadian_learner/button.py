"""Button platform exposing button.<zone>_resync_zone."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CircadianConfigEntry, CircadianZoneRuntime


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CircadianConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Resync Zone button entity."""
    runtime: CircadianZoneRuntime = entry.runtime_data
    async_add_entities([CircadianResyncZoneButton(runtime)])


class CircadianResyncZoneButton(ButtonEntity):
    """Button clearing active overrides and returning all active bulbs to autopilot."""

    _attr_has_entity_name = True
    _attr_translation_key = "resync_zone"
    _attr_name = "Resync zone"
    _attr_icon = "mdi:sync"

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the resync button."""
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_resync_zone"
        self._attr_device_info = runtime.device_info

    async def async_press(self) -> None:
        """Cancel pending timers, clear overrides, and smoothly resync active bulbs."""
        await self._runtime.controller.async_resync_zone()