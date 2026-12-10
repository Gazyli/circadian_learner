"""Binary sensor platform exposing binary_sensor.<zone>_lighting_needed."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import CircadianConfigEntry, CircadianZoneRuntime
from .coordinator import CircadianZoneCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CircadianConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Circadian Learner gatekeeper binary sensor."""
    async_add_entities([CircadianLightingNeededBinarySensor(entry.runtime_data)])


class CircadianLightingNeededBinarySensor(
    CoordinatorEntity[CircadianZoneCoordinator], BinarySensorEntity
):
    """Gatekeeper binary sensor indicating whether ambient light requires illumination."""

    _attr_has_entity_name = True
    _attr_translation_key = "lighting_needed"
    _attr_icon = "mdi:lightbulb-auto"

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the gatekeeper binary sensor."""
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_lighting_needed"
        self._attr_device_info = runtime.device_info

    @property
    def is_on(self) -> bool:
        """Return True when ambient illuminance is below threshold or latched."""
        return self.coordinator.lighting_needed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose live aggregated lux, thresholds, and latch diagnostics."""
        raw_lux_th = self._runtime.learner.lux_threshold
        agg_lux = self.coordinator.aggregated_lux
        pre_on_lux = self.coordinator.pre_on_lux
        return {
            "aggregated_lux": round(agg_lux, 1) if agg_lux is not None else None,
            "lux_threshold": round(raw_lux_th, 1),
            "unlatch_threshold": round(
                raw_lux_th + max(0.5, 0.25 * raw_lux_th), 2
            ),
            "pre_on_lux": (
                round(pre_on_lux, 1) if pre_on_lux is not None else None
            ),
            "any_light_on": bool(self._runtime.controller.get_active_lights()),
            "latch_entity_holding": self.coordinator.latch_entity_holding,
            "aggregation_mode": self.coordinator.aggregation,
        }