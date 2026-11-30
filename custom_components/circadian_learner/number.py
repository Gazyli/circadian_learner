"""Number platform exposing number.<zone>_lux_threshold."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import LIGHT_LUX
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CircadianConfigEntry, CircadianZoneRuntime
from .const import MAX_LUX_THRESHOLD, MIN_LUX_THRESHOLD


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CircadianConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the live gatekeeper lux threshold number entity."""
    runtime: CircadianZoneRuntime = entry.runtime_data
    async_add_entities([CircadianLuxThresholdNumber(runtime)])


class CircadianLuxThresholdNumber(NumberEntity):
    """Number entity exposing and allowing live edits to learned L_th."""

    _attr_has_entity_name = True
    _attr_translation_key = "lux_threshold"
    _attr_name = "Lux threshold"
    _attr_icon = "mdi:brightness-6"
    _attr_native_min_value = MIN_LUX_THRESHOLD
    _attr_native_max_value = MAX_LUX_THRESHOLD
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_mode = NumberMode.BOX

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the lux threshold number entity."""
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_lux_threshold"
        self._attr_device_info = runtime.device_info

    async def async_added_to_hass(self) -> None:
        """Subscribe to learner lux threshold updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._runtime.coordinator.register_lux_listener(
                self._handle_lux_updated
            )
        )

    @callback
    def _handle_lux_updated(self) -> None:
        """Write updated learned threshold state to Home Assistant."""
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        """Return current learned gatekeeper lux threshold."""
        return round(self._runtime.learner.lux_threshold, 1)

    async def async_set_native_value(self, value: float) -> None:
        """Update and persist manual lux threshold adjustment immediately."""
        await self._runtime.learner.async_set_lux_threshold(value)
        self._runtime.coordinator.notify_lux_threshold_changed()