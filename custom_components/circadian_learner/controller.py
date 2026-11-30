"""Hardware adaptation, Context ID tracking, override state machine, and dwell timers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import time
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_BRIGHTNESS_PCT,
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_MAX_COLOR_TEMP_KELVIN,
    ATTR_MIN_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_TRANSITION,
    ColorMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_ENTITY_ID,
    ATTR_SERVICE,
    ATTR_SERVICE_DATA,
    EVENT_CALL_SERVICE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import color as color_util

from .const import (
    AUTO_OFF_LEARNING_WINDOW_SEC,
    BRIGHTNESS_DEADBAND_PCT,
    CONF_LIGHTS,
    CONF_MANUAL_TRIGGERS,
    CONF_OVERRIDE_TIMEOUT_MIN,
    DEBOUNCE_SEC,
    DEFAULT_MANUAL_TRIGGERS,
    DEFAULT_OVERRIDE_TIMEOUT_MIN,
    DWELL_TIME_SEC,
    INITIAL_TURN_ON_TRANSITION,
    KELVIN_DEADBAND,
    MANUAL_TRIGGER_TTL_SEC,
    MATTER_SETTLING_BUFFER,
    PERIODIC_DRIFT_TRANSITION,
    RESYNC_TRANSITION,
)
from .coordinator import CircadianZoneCoordinator, CircadianZoneState
from .learner import CircadianLearnerModel

_LOGGER = logging.getLogger(__name__)

RGB_CAPABLE_MODES: set[ColorMode | str] = {
    ColorMode.HS,
    ColorMode.XY,
    ColorMode.RGB,
    ColorMode.RGBW,
    ColorMode.RGBWW,
    "hs",
    "xy",
    "rgb",
    "rgbw",
    "rgbww",
}

EXPLICIT_LIGHT_SERVICE_KEYS: set[str] = {
    "brightness",
    "brightness_pct",
    "brightness_step",
    "brightness_step_pct",
    "color_temp_kelvin",
    "color_temp",
    "kelvin",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
    "hs_color",
    "xy_color",
    "color_name",
    "profile",
    "effect",
}


@dataclass(slots=True)
class PendingDebounce:
    """Tracks an active 15s debounce window before scheduling a 120s dwell timer."""

    phi_0: float
    base_value: float
    user_value: float
    timer: CALLBACK_TYPE


class CircadianZoneController:
    """Manages light state listeners, Matter/ESPHome dispatch, and override pipelines."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: CircadianZoneCoordinator,
        learner: CircadianLearnerModel,
    ) -> None:
        """Initialize the zone hardware controller."""
        cfg = {**entry.data, **entry.options}
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.learner = learner

        self.lights: list[str] = list(cfg.get(CONF_LIGHTS, []))
        self.manual_triggers: list[str] = list(
            cfg.get(CONF_MANUAL_TRIGGERS, DEFAULT_MANUAL_TRIGGERS)
        )
        self.override_timeout_min: int = int(
            cfg.get(CONF_OVERRIDE_TIMEOUT_MIN, DEFAULT_OVERRIDE_TIMEOUT_MIN)
        )

        # Per-bulb override state & timestamps
        self.brightness_override: dict[str, bool] = {
            lid: False for lid in self.lights
        }
        self.kelvin_override: dict[str, bool] = {lid: False for lid in self.lights}
        self._brightness_override_since: dict[str, float | None] = {
            lid: None for lid in self.lights
        }
        self._kelvin_override_since: dict[str, float | None] = {
            lid: None for lid in self.lights
        }

        # Context ID & settling tracking
        self._app_context_ids: dict[str, float] = {}
        self._settling_until: dict[str, float] = {}
        self._human_trigger_contexts: dict[str, float] = {}
        self._explicit_scene_contexts: dict[str, float] = {}
        self._last_auto_on: dict[str, float | None] = {
            lid: None for lid in self.lights
        }

        # Learning pipelines: keyed by (entity_id, "brightness" | "kelvin")
        self._debounce_tasks: dict[tuple[str, str], PendingDebounce] = {}
        self._dwell_timers: dict[tuple[str, str], CALLBACK_TYPE] = {}
        self._upward_lux_dwell_timers: dict[str, CALLBACK_TYPE] = {}

        # Listener unsubscribe handles
        self._unsubs: list[CALLBACK_TYPE] = []
        self._trigger_device_ids: set[str] = set()

    @property
    def active_brightness_overrides(self) -> list[str]:
        """Return list of entity_ids currently under brightness override."""
        return [lid for lid, flag in self.brightness_override.items() if flag]

    @property
    def active_kelvin_overrides(self) -> list[str]:
        """Return list of entity_ids currently under Kelvin override."""
        return [lid for lid, flag in self.kelvin_override.items() if flag]

    def async_setup(self) -> None:
        """Initialize startup override flags and subscribe to state/bus events."""
        # Startup protection: preserve any already-on bulbs until off or resynced
        now = time.monotonic()
        for light_id in self.lights:
            state = self.hass.states.get(light_id)
            if state is not None and state.state == STATE_ON:
                self.brightness_override[light_id] = True
                self.kelvin_override[light_id] = True
                self._brightness_override_since[light_id] = now
                self._kelvin_override_since[light_id] = now

        if self.lights:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass,
                    self.lights,
                    self._handle_light_state_change,
                )
            )

        if self.manual_triggers:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass,
                    self.manual_triggers,
                    self._handle_manual_trigger_state_change,
                )
            )
            ent_reg = er.async_get(self.hass)
            for trigger_id in self.manual_triggers:
                reg_entry = ent_reg.async_get(trigger_id)
                if reg_entry is not None and reg_entry.device_id:
                    self._trigger_device_ids.add(reg_entry.device_id)

            for bus_event_type in ("zha_event", "mqtt"):
                self._unsubs.append(
                    self.hass.bus.async_listen(
                        bus_event_type, self._handle_remote_bus_event
                    )
                )
            self._unsubs.append(
                self.hass.bus.async_listen_once  # type: ignore[arg-type]
                if False
                else self.hass.bus.async_listen(
                    "*", self._handle_wildcard_esphome_event
                )
            )

        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_CALL_SERVICE, self._handle_call_service_event
            )
        )

    @callback
    def async_shutdown(self) -> None:
        """Unsubscribe all listeners and cancel all active timers."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self.cancel_all_timers()

    @callback
    def cancel_all_timers(self) -> None:
        """Cancel all pending 15s debounce and 120s dwell timers across the zone."""
        for pending in self._debounce_tasks.values():
            pending.timer()
        self._debounce_tasks.clear()

        for timer in self._dwell_timers.values():
            timer()
        self._dwell_timers.clear()

        for timer in self._upward_lux_dwell_timers.values():
            timer()
        self._upward_lux_dwell_timers.clear()

    @callback
    def _cancel_bulb_timers(self, entity_id: str) -> None:
        """Cancel pending debounce and dwell timers for a single bulb."""
        for axis in ("brightness", "kelvin"):
            key = (entity_id, axis)
            if key in self._debounce_tasks:
                self._debounce_tasks.pop(key).timer()
            if key in self._dwell_timers:
                self._dwell_timers.pop(key)()
        if entity_id in self._upward_lux_dwell_timers:
            self._upward_lux_dwell_timers.pop(entity_id)()

    @callback
    def clear_all_overrides(self) -> None:
        """Clear brightness and Kelvin overrides and timestamps for all zone lights."""
        for light_id in self.lights:
            self.brightness_override[light_id] = False
            self.kelvin_override[light_id] = False
            self._brightness_override_since[light_id] = None
            self._kelvin_override_since[light_id] = None

    @staticmethod
    def _prune_expiring_dict(store: dict[str, float], now: float) -> None:
        """Remove expired context ID entries."""
        expired = [cid for cid, expiry in store.items() if expiry <= now]
        for cid in expired:
            del store[cid]

    @callback
    def _record_human_trigger_context(self, context: Context | None) -> None:
        """Store a manual remote/button context ID with a 2.0s TTL."""
        if context is None or not context.id:
            return
        now = time.monotonic()
        self._prune_expiring_dict(self._human_trigger_contexts, now)
        self._human_trigger_contexts[context.id] = now + MANUAL_TRIGGER_TTL_SEC

    @callback
    def _handle_manual_trigger_state_change(self, event: Event) -> None:
        """Record context ID when a configured manual_triggers entity changes state."""
        self._record_human_trigger_context(event.context)

    @callback
    def _handle_remote_bus_event(self, event: Event) -> None:
        """Record context ID for ZHA/MQTT events originating from manual_triggers."""
        data = event.data or {}
        entity_id = data.get("entity_id")
        device_id = data.get("device_id")
        if (entity_id and entity_id in self.manual_triggers) or (
            device_id and device_id in self._trigger_device_ids
        ):
            self._record_human_trigger_context(event.context)

    @callback
    def _handle_wildcard_esphome_event(self, event: Event) -> None:
        """Record context ID for esphome.* bus events matching manual_triggers."""
        if not event.event_type.startswith("esphome."):
            return
        data = event.data or {}
        entity_id = data.get("entity_id")
        device_id = data.get("device_id")
        if (entity_id and entity_id in self.manual_triggers) or (
            device_id and device_id in self._trigger_device_ids
        ):
            self._record_human_trigger_context(event.context)

    @callback
    def _handle_call_service_event(self, event: Event) -> None:
        """Track non-app service calls that carry explicit scene/brightness/color data."""
        if event.context is None or not event.context.id:
            return
        now = time.monotonic()
        self._prune_expiring_dict(self._app_context_ids, now)
        if event.context.id in self._app_context_ids:
            return

        data = event.data or {}
        domain = data.get(ATTR_DOMAIN)
        service = data.get(ATTR_SERVICE)
        service_data = data.get(ATTR_SERVICE_DATA) or {}

        is_explicit = False
        if domain == "scene" and service == "turn_on":
            is_explicit = True
        elif domain == "light" and service == "turn_on":
            if any(key in service_data for key in EXPLICIT_LIGHT_SERVICE_KEYS):
                is_explicit = True

        if is_explicit:
            self._prune_expiring_dict(self._explicit_scene_contexts, now)
            self._explicit_scene_contexts[event.context.id] = now + 5.0

    def is_human_action(self, event: Event) -> bool:
        """Return True if event originated from direct UI or a manual_triggers device."""
        ctx = event.context
        if ctx is None:
            return True
        if ctx.parent_id is None:
            return True
        now = time.monotonic()
        self._prune_expiring_dict(self._human_trigger_contexts, now)
        return ctx.parent_id in self._human_trigger_contexts

    def _is_explicit_scene_action(self, event: Event) -> bool:
        """Return True if event came from an automation with explicit brightness/color."""
        ctx = event.context
        if ctx is None:
            return False
        now = time.monotonic()
        self._prune_expiring_dict(self._explicit_scene_contexts, now)
        if ctx.id in self._explicit_scene_contexts:
            return True
        if ctx.parent_id and ctx.parent_id in self._explicit_scene_contexts:
            return True
        return False

    def _is_light_on(self, entity_id: str) -> bool:
        """Return True if the specified bulb state is currently 'on'."""
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_ON

    def _any_light_on(self) -> bool:
        """Return True if any bulb in the zone is currently 'on'."""
        return any(self._is_light_on(lid) for lid in self.lights)

    @staticmethod
    def _get_bulb_kelvin_bounds(
        state: State | None, fallback_min: int, fallback_max: int
    ) -> tuple[int, int]:
        """Read hardware min/max Kelvin bounds from bulb state attributes."""
        if state is None:
            return fallback_min, fallback_max

        attrs = state.attributes
        min_k = attrs.get(ATTR_MIN_COLOR_TEMP_KELVIN)
        max_k = attrs.get(ATTR_MAX_COLOR_TEMP_KELVIN)

        if min_k is None and attrs.get("max_mireds"):
            try:
                min_k = color_util.color_temperature_mired_to_kelvin(
                    int(attrs["max_mireds"])
                )
            except (ValueError, TypeError, ZeroDivisionError):
                min_k = None

        if max_k is None and attrs.get("min_mireds"):
            try:
                max_k = color_util.color_temperature_mired_to_kelvin(
                    int(attrs["min_mireds"])
                )
            except (ValueError, TypeError, ZeroDivisionError):
                max_k = None

        resolved_min = int(min_k) if min_k is not None else fallback_min
        resolved_max = int(max_k) if max_k is not None else fallback_max
        if resolved_min > resolved_max:
            resolved_min, resolved_max = resolved_max, resolved_min
        return resolved_min, resolved_max

    def _clamp_kelvin_for_bulb(self, state: State | None, raw_kelvin: float) -> int:
        """Clamp target Kelvin to the individual bulb's hardware supported bounds."""
        min_k, max_k = self._get_bulb_kelvin_bounds(
            state, self.coordinator.min_kelvin, self.coordinator.max_kelvin
        )
        return int(round(min(max_k, max(min_k, raw_kelvin))))

    @staticmethod
    def _supports_color_temp(state: State | None) -> bool:
        """Return True if bulb supports ColorMode.COLOR_TEMP."""
        if state is None:
            return False
        modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or []
        return ColorMode.COLOR_TEMP in modes or "color_temp" in modes

    @staticmethod
    def _supports_rgb_family(state: State | None) -> bool:
        """Return True if bulb supports RGB/HS/XY color modes."""
        if state is None:
            return False
        modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or []
        return any(mode in RGB_CAPABLE_MODES for mode in modes)

    @staticmethod
    def _get_brightness_pct(state: State) -> float | None:
        """Extract current brightness percentage (0..100) from light state."""
        raw = state.attributes.get(ATTR_BRIGHTNESS)
        if raw is None:
            return None
        try:
            return (float(raw) / 255.0) * 100.0
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _get_kelvin(state: State) -> float | None:
        """Extract current color temperature in Kelvin from light state."""
        raw_k = state.attributes.get(ATTR_COLOR_TEMP_KELVIN)
        if raw_k is not None:
            try:
                return float(raw_k)
            except (ValueError, TypeError):
                pass
        raw_mireds = state.attributes.get("color_temp")
        if raw_mireds is not None:
            try:
                mired_val = float(raw_mireds)
                if mired_val > 0:
                    return float(
                        color_util.color_temperature_mired_to_kelvin(mired_val)
                    )
            except (ValueError, TypeError, ZeroDivisionError):
                pass
        return None

    async def async_apply_targets(
        self,
        entity_ids: list[str],
        transition: float,
        *,
        respect_overrides: bool = True,
        state_override: CircadianZoneState | None = None,
    ) -> None:
        """Batch and dispatch circadian targets to active lights with Context tracking."""
        if not entity_ids:
            return

        zone_state = state_override or self.coordinator.data
        if zone_state is None:
            zone_state = await self.coordinator.async_refresh() or self.coordinator.data
        if zone_state is None:
            return

        # Group bulbs sharing identical (brightness_pct, color_mode_tag, color_payload)
        batches: dict[
            tuple[int | None, str | None, int | tuple[int, int, int] | None],
            list[str],
        ] = {}

        for light_id in entity_ids:
            state = self.hass.states.get(light_id)
            if state is None or state.state != STATE_ON:
                continue

            send_b = not (
                respect_overrides and self.brightness_override.get(light_id, False)
            )
            send_k = not (
                respect_overrides and self.kelvin_override.get(light_id, False)
            )

            if not send_b and not send_k:
                continue

            b_val: int | None = zone_state.target_brightness if send_b else None
            mode_tag: str | None = None
            color_val: int | tuple[int, int, int] | None = None

            if send_k:
                clamped_k = self._clamp_kelvin_for_bulb(
                    state, zone_state.target_kelvin
                )
                if self._supports_color_temp(state):
                    mode_tag = "kelvin"
                    color_val = clamped_k
                elif self._supports_rgb_family(state):
                    r, g, b = color_util.color_temperature_to_rgb(clamped_k)
                    mode_tag = "rgb"
                    color_val = (int(r), int(g), int(b))

            if b_val is None and color_val is None:
                continue

            batch_key = (b_val, mode_tag, color_val)
            batches.setdefault(batch_key, []).append(light_id)

        now = time.monotonic()
        self._prune_expiring_dict(self._app_context_ids, now)

        for (b_val, mode_tag, color_val), target_ids in batches.items():
            ctx = Context()
            self._app_context_ids[ctx.id] = now + max(
                transition + MATTER_SETTLING_BUFFER + 5.0, 15.0
            )
            settling_deadline = now + transition + MATTER_SETTLING_BUFFER
            for lid in target_ids:
                self._settling_until[lid] = settling_deadline

            service_data: dict[str, Any] = {
                ATTR_ENTITY_ID: target_ids,
                ATTR_TRANSITION: transition,
            }
            if b_val is not None:
                service_data[ATTR_BRIGHTNESS_PCT] = b_val
            if mode_tag == "kelvin" and isinstance(color_val, int):
                service_data[ATTR_COLOR_TEMP_KELVIN] = color_val
            elif mode_tag == "rgb" and isinstance(color_val, tuple):
                service_data[ATTR_RGB_COLOR] = list(color_val)

            await self.hass.services.async_call(
                "light",
                "turn_on",
                service_data,
                blocking=False,
                context=ctx,
            )

    async def async_resync_zone(self) -> None:
        """Cancel timers, clear all overrides, and smoothly resync active lights (1.5s)."""
        self.cancel_all_timers()
        self.clear_all_overrides()
        active_lights = [lid for lid in self.lights if self._is_light_on(lid)]
        await self.async_apply_targets(
            active_lights,
            transition=RESYNC_TRANSITION,
            respect_overrides=False,
        )

    async def async_periodic_tick(self, zone_state: CircadianZoneState) -> None:
        """Handle 60s coordinator tick: expire timed-out overrides and drift active lights."""
        if not self.coordinator.adaptive_lighting:
            return

        now = time.monotonic()
        if self.override_timeout_min > 0:
            timeout_sec = self.override_timeout_min * 60.0
            for light_id in self.lights:
                b_since = self._brightness_override_since.get(light_id)
                if (
                    self.brightness_override.get(light_id, False)
                    and b_since is not None
                    and (now - b_since) >= timeout_sec
                ):
                    self.brightness_override[light_id] = False
                    self._brightness_override_since[light_id] = None

                k_since = self._kelvin_override_since.get(light_id)
                if (
                    self.kelvin_override.get(light_id, False)
                    and k_since is not None
                    and (now - k_since) >= timeout_sec
                ):
                    self.kelvin_override[light_id] = False
                    self._kelvin_override_since[light_id] = None

        active_lights = [lid for lid in self.lights if self._is_light_on(lid)]
        await self.async_apply_targets(
            active_lights,
            transition=PERIODIC_DRIFT_TRANSITION,
            respect_overrides=True,
            state_override=zone_state,
        )

    @callback
    def _handle_light_state_change(self, event: Event) -> None:
        """Process light state transitions per the exact 4-stage transition matrix."""
        entity_id: str | None = event.data.get("entity_id")
        if entity_id is None or entity_id not in self.lights:
            return

        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        now = time.monotonic()

        # 1. Self-Triggered / Settling check
        self._prune_expiring_dict(self._app_context_ids, now)
        if event.context is not None and event.context.id in self._app_context_ids:
            return
        if now < self._settling_until.get(entity_id, 0.0):
            return

        human = self.is_human_action(event)

        # 2. Transition any -> off
        if new_state is None or new_state.state == STATE_OFF:
            self.brightness_override[entity_id] = False
            self.kelvin_override[entity_id] = False
            self._brightness_override_since[entity_id] = None
            self._kelvin_override_since[entity_id] = None
            self._cancel_bulb_timers(entity_id)

            auto_on_ts = self._last_auto_on.get(entity_id)
            self._last_auto_on[entity_id] = None

            if (
                human
                and not self.coordinator.sleep_mode
                and auto_on_ts is not None
                and (now - auto_on_ts) <= AUTO_OFF_LEARNING_WINDOW_SEC
                and self.coordinator.pre_on_lux is not None
            ):
                pre_on = self.coordinator.pre_on_lux
                self.hass.async_create_task(
                    self._async_commit_too_bright(pre_on)
                )

            if not self._any_light_on():
                self.coordinator.on_all_lights_off()
            return

        # Ignore unavailable/unknown states
        if new_state.state != STATE_ON:
            return

        # 3. Transition off / unavailable / unknown -> on
        if old_state is None or old_state.state in (
            STATE_OFF,
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            other_lights_were_on = any(
                lid != entity_id and self._is_light_on(lid) for lid in self.lights
            )
            was_lighting_needed = self.coordinator.lighting_needed

            self.brightness_override[entity_id] = False
            self.kelvin_override[entity_id] = False
            self._brightness_override_since[entity_id] = None
            self._kelvin_override_since[entity_id] = None
            self._cancel_bulb_timers(entity_id)

            explicit_scene = (not human) and (
                self._is_explicit_scene_action(event)
                or (
                    self._supports_color_temp(new_state)
                    and new_state.attributes.get(ATTR_COLOR_MODE) in RGB_CAPABLE_MODES
                )
            )

            if explicit_scene:
                self.brightness_override[entity_id] = True
                self.kelvin_override[entity_id] = True
                self._brightness_override_since[entity_id] = now
                self._kelvin_override_since[entity_id] = now
                self.coordinator.on_light_turned_on()
                return

            if not human:
                self._last_auto_on[entity_id] = now
                if not other_lights_were_on:
                    self.coordinator.snapshot_pre_on_lux()
            else:
                self._last_auto_on[entity_id] = None
                if not was_lighting_needed and not self.coordinator.sleep_mode:
                    self._schedule_upward_lux_dwell(entity_id)

            self.coordinator.on_light_turned_on()

            if self.coordinator.adaptive_lighting:
                self.hass.async_create_task(
                    self.async_apply_targets(
                        [entity_id],
                        transition=INITIAL_TURN_ON_TRANSITION,
                        respect_overrides=False,
                    )
                )
            return

        # 4. Transition on -> on (Attribute Change)
        if not self.coordinator.adaptive_lighting or not human:
            return

        zone_state = self.coordinator.data
        if zone_state is None:
            return

        color_mode = new_state.attributes.get(ATTR_COLOR_MODE)

        # RGB Accent Detection: suppress Kelvin learning & lock Kelvin override
        if self._supports_color_temp(new_state) and color_mode in RGB_CAPABLE_MODES:
            self.kelvin_override[entity_id] = True
            self._kelvin_override_since[entity_id] = now
            for axis in ("kelvin",):
                key = (entity_id, axis)
                if key in self._debounce_tasks:
                    self._debounce_tasks.pop(key).timer()
                if key in self._dwell_timers:
                    self._dwell_timers.pop(key)()

        # Independent Brightness Axis Override
        new_brightness_pct = self._get_brightness_pct(new_state)
        if new_brightness_pct is not None:
            expected_b = float(zone_state.target_brightness)
            if abs(new_brightness_pct - expected_b) > BRIGHTNESS_DEADBAND_PCT:
                self.brightness_override[entity_id] = True
                self._brightness_override_since[entity_id] = now
                if not self.coordinator.sleep_mode:
                    self._schedule_curve_debounce(
                        entity_id=entity_id,
                        axis="brightness",
                        base_value=zone_state.base_brightness,
                        user_value=new_brightness_pct,
                    )

        # Independent Kelvin Axis Override (only when operating in COLOR_TEMP mode)
        if color_mode in (ColorMode.COLOR_TEMP, "color_temp"):
            new_kelvin = self._get_kelvin(new_state)
            if new_kelvin is not None:
                expected_k = float(
                    self._clamp_kelvin_for_bulb(
                        new_state, zone_state.target_kelvin
                    )
                )
                if abs(new_kelvin - expected_k) > KELVIN_DEADBAND:
                    self.kelvin_override[entity_id] = True
                    self._kelvin_override_since[entity_id] = now
                    if not self.coordinator.sleep_mode:
                        clamped_base_k = float(
                            self._clamp_kelvin_for_bulb(
                                new_state, zone_state.base_kelvin
                            )
                        )
                        self._schedule_curve_debounce(
                            entity_id=entity_id,
                            axis="kelvin",
                            base_value=clamped_base_k,
                            user_value=new_kelvin,
                        )

    @callback
    def _schedule_curve_debounce(
        self,
        entity_id: str,
        axis: str,
        base_value: float,
        user_value: float,
    ) -> None:
        """Start or restart the 15-second debounce timer before 120s dwell verification."""
        key = (entity_id, axis)

        # Cancel any prior dwell timer on this axis since the user adjusted again
        if key in self._dwell_timers:
            self._dwell_timers.pop(key)()

        if key in self._debounce_tasks:
            existing = self._debounce_tasks[key]
            existing.timer()
            phi_0 = existing.phi_0
            recorded_base = existing.base_value
        else:
            phi_0 = self.coordinator.compute_solar_phase()
            recorded_base = base_value

        @callback
        def _debounce_settled(_now: datetime) -> None:
            settled = self._debounce_tasks.pop(key, None)
            if settled is None:
                return
            self._schedule_curve_dwell(
                entity_id=entity_id,
                axis=axis,
                phi_0=settled.phi_0,
                base_value=settled.base_value,
                user_value=settled.user_value,
            )

        timer = async_call_later(self.hass, DEBOUNCE_SEC, _debounce_settled)
        self._debounce_tasks[key] = PendingDebounce(
            phi_0=phi_0,
            base_value=recorded_base,
            user_value=user_value,
            timer=timer,
        )

    @callback
    def _schedule_curve_dwell(
        self,
        entity_id: str,
        axis: str,
        phi_0: float,
        base_value: float,
        user_value: float,
    ) -> None:
        """Schedule 120-second dwell verification before committing curve delta."""
        key = (entity_id, axis)
        if key in self._dwell_timers:
            self._dwell_timers.pop(key)()

        @callback
        def _dwell_complete(_now: datetime) -> None:
            self._dwell_timers.pop(key, None)
            if (
                not self._is_light_on(entity_id)
                or not self.coordinator.adaptive_lighting
                or self.coordinator.sleep_mode
            ):
                return
            if axis == "brightness" and not self.brightness_override.get(
                entity_id, False
            ):
                return
            if axis == "kelvin" and not self.kelvin_override.get(entity_id, False):
                return

            self.hass.async_create_task(
                self._async_commit_curve_point(
                    axis=axis,
                    phi_0=phi_0,
                    base_value=base_value,
                    user_value=user_value,
                )
            )

        self._dwell_timers[key] = async_call_later(
            self.hass, DWELL_TIME_SEC, _dwell_complete
        )

    async def _async_commit_curve_point(
        self,
        axis: str,
        phi_0: float,
        base_value: float,
        user_value: float,
    ) -> None:
        """Persist dwell-verified override observation and refresh coordinator."""
        if self.coordinator.sleep_mode:
            return
        num_bulbs = max(1, len(self.lights))
        if axis == "brightness":
            await self.learner.async_record_brightness_override(
                phi_0=phi_0,
                base_brightness=base_value,
                user_brightness=user_value,
                num_bulbs=num_bulbs,
            )
        elif axis == "kelvin":
            await self.learner.async_record_kelvin_override(
                phi_0=phi_0,
                base_kelvin=base_value,
                user_kelvin=user_value,
                num_bulbs=num_bulbs,
            )
        await self.coordinator.async_request_refresh()

    @callback
    def _schedule_upward_lux_dwell(self, entity_id: str) -> None:
        """Snapshot current ambient lux and schedule 120s dwell for upward lux update."""
        lux_at_turn_on = self.coordinator.aggregated_lux
        if lux_at_turn_on is None or lux_at_turn_on > self.learner.plausibility_gate:
            return

        if entity_id in self._upward_lux_dwell_timers:
            self._upward_lux_dwell_timers.pop(entity_id)()

        @callback
        def _lux_dwell_complete(_now: datetime) -> None:
            self._upward_lux_dwell_timers.pop(entity_id, None)
            if not self._is_light_on(entity_id) or self.coordinator.sleep_mode:
                return
            self.hass.async_create_task(
                self._async_commit_too_dark(lux_at_turn_on)
            )

        self._upward_lux_dwell_timers[entity_id] = async_call_later(
            self.hass, DWELL_TIME_SEC, _lux_dwell_complete
        )

    async def _async_commit_too_dark(self, lux_agg: float) -> None:
        """Commit upward lux threshold update and notify dependent entities."""
        if self.coordinator.sleep_mode:
            return
        if await self.learner.async_record_too_dark(lux_agg):
            self.coordinator.notify_lux_threshold_changed()

    async def _async_commit_too_bright(self, pre_on_lux: float) -> None:
        """Commit downward lux threshold update and notify dependent entities."""
        if self.coordinator.sleep_mode:
            return
        if await self.learner.async_record_too_bright(pre_on_lux):
            self.coordinator.notify_lux_threshold_changed()