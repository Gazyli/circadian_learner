"""Number platform exposing number.<zone>_lux_threshold."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import LIGHT_LUX
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import CircadianConfigEntry, CircadianZoneRuntime
from .const import MAX_LUX_THRESHOLD, MIN_LUX_THRESHOLD
from .coordinator import CircadianZoneCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CircadianConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the live gatekeeper lux threshold number entity."""
    async_add_entities([CircadianLuxThresholdNumber(entry.runtime_data)])


class CircadianLuxThresholdNumber(
    CoordinatorEntity[CircadianZoneCoordinator], NumberEntity
):
    """Number entity exposing and allowing live edits to learned L_th."""

    _attr_has_entity_name = True
    _attr_translation_key = "lux_threshold"
    _attr_icon = "mdi:brightness-6"
    _attr_native_min_value = MIN_LUX_THRESHOLD
    _attr_native_max_value = MAX_LUX_THRESHOLD
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_mode = NumberMode.BOX

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the lux threshold number entity."""
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_lux_threshold"
        self._attr_device_info = runtime.device_info

    @property
    def native_value(self) -> float:
        """Return current learned gatekeeper lux threshold."""
        return round(self._runtime.learner.lux_threshold, 1)

    async def async_set_native_value(self, value: float) -> None:
        """Update and persist manual lux threshold adjustment immediately."""
        await self._runtime.learner.async_set_lux_threshold(value)
        self._runtime.coordinator.notify_lux_threshold_changed()
        self.async_write_ha_state()