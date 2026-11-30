"""Switch platform exposing adaptive_lighting and sleep_mode switches."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import CircadianConfigEntry, CircadianZoneRuntime
from .const import INITIAL_TURN_ON_TRANSITION, RESYNC_TRANSITION
from .coordinator import CircadianZoneCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CircadianConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up adaptive_lighting and sleep_mode switches for a zone."""
    runtime: CircadianZoneRuntime = entry.runtime_data
    async_add_entities(
        [
            CircadianAdaptiveLightingSwitch(runtime),
            CircadianSleepModeSwitch(runtime),
        ]
    )


class CircadianAdaptiveLightingSwitch(
    CoordinatorEntity[CircadianZoneCoordinator], SwitchEntity, RestoreEntity
):
    """Master toggle for automatic circadian updates and diagnostic attributes."""

    _attr_has_entity_name = True
    _attr_translation_key = "adaptive_lighting"
    _attr_name = "Adaptive lighting"
    _attr_icon = "mdi:theme-light-dark"

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the adaptive lighting master switch."""
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_adaptive_lighting"
        self._attr_device_info = runtime.device_info

    async def async_added_to_hass(self) -> None:
        """Restore prior switch state (defaults to ON)."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self.coordinator.adaptive_lighting = last_state.state == STATE_ON
        else:
            self.coordinator.adaptive_lighting = True

    @property
    def is_on(self) -> bool:
        """Return True if adaptive lighting autopilot is enabled."""
        return self.coordinator.adaptive_lighting

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose required solar, target, learned threshold, and override diagnostics."""
        data = self.coordinator.data
        solar_phase = (
            round(data.solar_phase, 4)
            if data is not None
            else round(self.coordinator.compute_solar_phase(), 4)
        )
        target_b = (
            data.target_brightness
            if data is not None
            else int(round(self.coordinator.compute_base_brightness(solar_phase)))
        )
        target_k = (
            int(round(data.target_kelvin))
            if data is not None
            else int(round(self.coordinator.compute_base_kelvin(solar_phase)))
        )

        return {
            "solar_phase": solar_phase,
            "target_brightness_pct": target_b,
            "target_kelvin": target_k,
            "learned_lux_threshold": round(
                self._runtime.learner.lux_threshold, 1
            ),
            "active_brightness_overrides": (
                self._runtime.controller.active_brightness_overrides
            ),
            "active_kelvin_overrides": (
                self._runtime.controller.active_kelvin_overrides
            ),
            "brightness_points_count": (
                self._runtime.learner.brightness_points_count
            ),
            "kelvin_points_count": self._runtime.learner.kelvin_points_count,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable autopilot, clear overrides, and immediately apply targets."""
        self.coordinator.adaptive_lighting = True
        self._runtime.controller.cancel_all_timers()
        self._runtime.controller.clear_all_overrides()
        await self.coordinator.async_refresh()

        active_lights = [
            lid
            for lid in self._runtime.controller.lights
            if self.hass.states.get(lid) is not None
            and self.hass.states.get(lid).state == STATE_ON  # type: ignore[union-attr]
        ]
        await self._runtime.controller.async_apply_targets(
            active_lights,
            transition=INITIAL_TURN_ON_TRANSITION,
            respect_overrides=False,
        )
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable automatic circadian commands and clear active overrides."""
        self.coordinator.adaptive_lighting = False
        self._runtime.controller.cancel_all_timers()
        self._runtime.controller.clear_all_overrides()
        self.async_write_ha_state()


class CircadianSleepModeSwitch(
    CoordinatorEntity[CircadianZoneCoordinator], SwitchEntity, RestoreEntity
):
    """Switch forcing fixed nightlight targets and suspending machine learning."""

    _attr_has_entity_name = True
    _attr_translation_key = "sleep_mode"
    _attr_name = "Sleep mode"
    _attr_icon = "mdi:weather-night"

    def __init__(self, runtime: CircadianZoneRuntime) -> None:
        """Initialize the sleep mode switch."""
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_sleep_mode"
        self._attr_device_info = runtime.device_info

    async def async_added_to_hass(self) -> None:
        """Restore prior sleep mode state (defaults to OFF)."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self.coordinator.sleep_mode = last_state.state == STATE_ON
        else:
            self.coordinator.sleep_mode = False

    @property
    def is_on(self) -> bool:
        """Return True if sleep mode is active."""
        return self.coordinator.sleep_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Activate sleep mode, clear overrides, suspend learning, and apply nightlight."""
        self.coordinator.sleep_mode = True
        self._runtime.controller.cancel_all_timers()
        self._runtime.controller.clear_all_overrides()
        await self.coordinator.async_refresh()

        active_lights = [
            lid
            for lid in self._runtime.controller.lights
            if self.hass.states.get(lid) is not None
            and self.hass.states.get(lid).state == STATE_ON  # type: ignore[union-attr]
        ]
        await self._runtime.controller.async_apply_targets(
            active_lights,
            transition=INITIAL_TURN_ON_TRANSITION,
            respect_overrides=False,
        )
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Deactivate sleep mode, resume learning, and restore circadian targets."""
        self.coordinator.sleep_mode = False
        await self.coordinator.async_refresh()

        if self.coordinator.adaptive_lighting:
            active_lights = [
                lid
                for lid in self._runtime.controller.lights
                if self.hass.states.get(lid) is not None
                and self.hass.states.get(lid).state == STATE_ON  # type: ignore[union-attr]
            ]
            await self._runtime.controller.async_apply_targets(
                active_lights,
                transition=RESYNC_TRANSITION,
                respect_overrides=False,
            )
        self.async_write_ha_state()