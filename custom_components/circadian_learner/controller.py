"""Hardware adaptation, Context ID tracking, override state machine, and dwell timers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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
    brightness_supported,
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
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import config_validation as cv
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

RGB_CAPABLE_MODES: set[ColorMode] = {
    ColorMode.HS,
    ColorMode.XY,
    ColorMode.RGB,
    ColorMode.RGBW,
    ColorMode.RGBWW,
}

EXPLICIT_LIGHT_SERVICE_KEYS: set[str] = {
    "brightness",
    "brightness_pct",
    "brightness_step",
    "brightness_step_pct",
    "color_temp_kelvin",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
    "hs_color",
    "xy_color",
    "color_name",
    "profile",
    "effect",
}

DRIFT_BRIGHTNESS_TOLERANCE_PCT = 0.5
DRIFT_KELVIN_TOLERANCE = 15.0
DRIFT_RGB_TOLERANCE = 2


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

        self._app_context_ids: dict[str, float] = {}
        self._settling_until: dict[str, float] = {}
        self._human_trigger_contexts: dict[str, float] = {}
        self._automated_service_contexts: dict[str, float] = {}
        self._explicit_scene_contexts: dict[tuple[str, str | None], float] = {}
        self._last_auto_on: dict[str, float | None] = {
            lid: None for lid in self.lights
        }

        self._debounce_tasks: dict[tuple[str, str], PendingDebounce] = {}
        self._dwell_timers: dict[tuple[str, str], CALLBACK_TYPE] = {}
        self._upward_lux_dwell_timers: dict[str, CALLBACK_TYPE] = {}
        self._unsubs: list[CALLBACK_TYPE] = []

    @property
    def active_brightness_overrides(self) -> list[str]:
        """Return list of entity_ids currently under brightness override."""
        return [lid for lid, flag in self.brightness_override.items() if flag]

    @property
    def active_kelvin_overrides(self) -> list[str]:
        """Return list of entity_ids currently under Kelvin override."""
        return [lid for lid, flag in self.kelvin_override.items() if flag]

    def get_active_lights(self) -> list[str]:
        """Return list of zone light entity_ids currently in state 'on'."""
        return [lid for lid in self.lights if self._is_light_on(lid)]

    def async_setup(self) -> None:
        """Initialize startup override flags and subscribe to state/service events."""
        now = time.monotonic()
        zone_state = self.coordinator.data

        for light_id in self.lights:
            state = self.hass.states.get(light_id)
            if state is None or state.state != STATE_ON:
                continue

            if zone_state is None:
                self.brightness_override[light_id] = True
                self.kelvin_override[light_id] = True
                self._brightness_override_since[light_id] = now
                self._kelvin_override_since[light_id] = now
                continue

            cur_b = self._get_brightness_pct(state)
            if (
                cur_b is not None
                and abs(cur_b - float(zone_state.target_brightness))
                > BRIGHTNESS_DEADBAND_PCT
            ):
                self.brightness_override[light_id] = True
                self._brightness_override_since[light_id] = now

            color_mode = state.attributes.get(ATTR_COLOR_MODE)
            if color_mode == ColorMode.COLOR_TEMP:
                cur_k = self._get_kelvin(state)
                expected_k = float(
                    self._clamp_kelvin_for_bulb(state, zone_state.target_kelvin)
                )
                if cur_k is not None and abs(cur_k - expected_k) > KELVIN_DEADBAND:
                    self.kelvin_override[light_id] = True
                    self._kelvin_override_since[light_id] = now
            elif color_mode in RGB_CAPABLE_MODES:
                if self._supports_color_temp(state) or self._is_rgb_accent(
                    state, zone_state.target_kelvin
                ):
                    self.kelvin_override[light_id] = True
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

        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_CALL_SERVICE,
                self._handle_call_service_event,
                event_filter=self._filter_light_or_scene_service,
            )
        )

    @staticmethod
    @callback
    def _filter_light_or_scene_service(event_data: dict[str, Any]) -> bool:
        """Filter bus events to light/scene domain service calls."""
        return event_data.get(ATTR_DOMAIN) in ("light", "scene")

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
    def _prune_expiring_dict(store: dict[Any, float], now: float) -> None:
        """Remove expired context ID entries."""
        for key in [k for k, expiry in store.items() if expiry <= now]:
            del store[key]

    @callback
    def _handle_manual_trigger_state_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Record context ID with a 2.0s TTL when a manual remote/button fires."""
        if event.context is None or not event.context.id:
            return
        now = time.monotonic()
        self._prune_expiring_dict(self._human_trigger_contexts, now)
        self._human_trigger_contexts[event.context.id] = now + MANUAL_TRIGGER_TTL_SEC

    @callback
    def _handle_call_service_event(self, event: Event) -> None:
        """Track non-app service calls for automation vs. explicit scene detection."""
        ctx = event.context
        if ctx is None or not ctx.id:
            return

        now = time.monotonic()
        self._prune_expiring_dict(self._app_context_ids, now)
        if ctx.id in self._app_context_ids or (
            ctx.parent_id and ctx.parent_id in self._app_context_ids
        ):
            return

        # Propagate manual trigger context across automation -> script -> light hops
        self._prune_expiring_dict(self._human_trigger_contexts, now)
        if ctx.parent_id and ctx.parent_id in self._human_trigger_contexts:
            self._human_trigger_contexts[ctx.id] = (
                now + MANUAL_TRIGGER_TTL_SEC
            )

        if ctx.user_id is None and ctx.id not in self._human_trigger_contexts:
            self._prune_expiring_dict(self._automated_service_contexts, now)
            self._automated_service_contexts[ctx.id] = now + 5.0

        data = event.data or {}
        domain = data.get(ATTR_DOMAIN)
        service = data.get(ATTR_SERVICE)
        service_data = data.get(ATTR_SERVICE_DATA) or {}

        is_explicit = (domain == "scene" and service == "turn_on") or (
            domain == "light"
            and service == "turn_on"
            and any(key in service_data for key in EXPLICIT_LIGHT_SERVICE_KEYS)
            and not self._matches_circadian_targets(service_data)
        )
        if is_explicit:
            self._prune_expiring_dict(self._explicit_scene_contexts, now)
            raw_targets = service_data.get(ATTR_ENTITY_ID)
            if domain == "light" and raw_targets:
                for target_id in cv.ensure_list(raw_targets):
                    self._explicit_scene_contexts[(ctx.id, str(target_id))] = (
                        now + 5.0
                    )
            else:
                self._explicit_scene_contexts[(ctx.id, None)] = now + 5.0

    def _matches_circadian_targets(self, service_data: dict[str, Any]) -> bool:
        """Return True if a light.turn_on only carries the zone's current targets.

        Lets automations turn lights on directly at the circadian brightness/Kelvin
        (avoiding a flash at the bulb's last level) without the call being treated
        as an explicit scene that locks overrides and skips learning bookkeeping.
        """
        explicit_keys = {k for k in service_data if k in EXPLICIT_LIGHT_SERVICE_KEYS}
        if not explicit_keys or not explicit_keys <= {
            ATTR_BRIGHTNESS_PCT,
            ATTR_COLOR_TEMP_KELVIN,
        }:
            return False

        zone_state = self.coordinator.data
        if zone_state is None:
            return False

        try:
            if ATTR_BRIGHTNESS_PCT in service_data and (
                abs(
                    float(service_data[ATTR_BRIGHTNESS_PCT])
                    - float(zone_state.target_brightness)
                )
                > BRIGHTNESS_DEADBAND_PCT
            ):
                return False
            if ATTR_COLOR_TEMP_KELVIN in service_data and (
                abs(
                    float(service_data[ATTR_COLOR_TEMP_KELVIN])
                    - float(zone_state.target_kelvin)
                )
                > KELVIN_DEADBAND
            ):
                return False
        except (TypeError, ValueError):
            return False
        return True

    def is_human_action(self, event: Event[EventStateChangedData]) -> bool:
        """Return True if event came from a HA user, manual trigger, or physical switch."""
        ctx = event.context
        if ctx is None:
            return False
        if ctx.user_id is not None:
            return True

        now = time.monotonic()
        self._prune_expiring_dict(self._human_trigger_contexts, now)
        if ctx.id in self._human_trigger_contexts or (
            ctx.parent_id is not None
            and ctx.parent_id in self._human_trigger_contexts
        ):
            return True

        # Device-initiated state change (e.g., physical wall switch / bound remote)
        # has no user_id, no parent_id, and no preceding HA service call.
        self._prune_expiring_dict(self._automated_service_contexts, now)
        return (
            ctx.parent_id is None
            and ctx.id not in self._automated_service_contexts
        )

    def _is_explicit_scene_action(
        self, event: Event[EventStateChangedData], entity_id: str
    ) -> bool:
        """Return True if event came from a call with explicit scene/brightness/color."""
        ctx = event.context
        if ctx is None:
            return False
        now = time.monotonic()
        self._prune_expiring_dict(self._explicit_scene_contexts, now)
        context_ids = [ctx.id]
        if ctx.parent_id:
            context_ids.append(ctx.parent_id)
        return any(
            (cid, entity_id) in self._explicit_scene_contexts
            or (cid, None) in self._explicit_scene_contexts
            for cid in context_ids
        )

    def _is_light_on(self, entity_id: str) -> bool:
        """Return True if the specified bulb state is currently 'on'."""
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_ON

    def _clamp_kelvin_for_bulb(self, state: State | None, raw_kelvin: float) -> int:
        """Clamp target Kelvin to the individual bulb's hardware supported bounds."""
        min_k = self.coordinator.min_kelvin
        max_k = self.coordinator.max_kelvin
        if state is not None:
            attrs = state.attributes
            if (hw_min := attrs.get(ATTR_MIN_COLOR_TEMP_KELVIN)) is not None:
                min_k = int(hw_min)
            if (hw_max := attrs.get(ATTR_MAX_COLOR_TEMP_KELVIN)) is not None:
                max_k = int(hw_max)
            if min_k > max_k:
                min_k, max_k = max_k, min_k
        return int(round(min(max_k, max(min_k, raw_kelvin))))

    @staticmethod
    def _supports_color_temp(state: State | None) -> bool:
        """Return True if bulb supports ColorMode.COLOR_TEMP."""
        if state is None:
            return False
        modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or ()
        return ColorMode.COLOR_TEMP in modes

    @staticmethod
    def _supports_rgb_family(state: State | None) -> bool:
        """Return True if bulb supports RGB/HS/XY color modes."""
        if state is None:
            return False
        modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or ()
        return any(mode in RGB_CAPABLE_MODES for mode in modes)

    def _is_rgb_accent(self, state: State, target_kelvin: float) -> bool:
        """Return True if an RGB-only bulb's color diverges from circadian white."""
        cur_rgb = state.attributes.get(ATTR_RGB_COLOR)
        if not isinstance(cur_rgb, (list, tuple)) or len(cur_rgb) != 3:
            return False
        clamped_k = self._clamp_kelvin_for_bulb(state, target_kelvin)
        r, g, b = color_util.color_temperature_to_rgb(clamped_k)
        target_rgb = (int(r), int(g), int(b))
        return any(
            abs(int(cur_rgb[i]) - target_rgb[i]) > (DRIFT_RGB_TOLERANCE * 3)
            for i in range(3)
        )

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
        if raw_k is None:
            return None
        try:
            return float(raw_k)
        except (ValueError, TypeError):
            return None

    async def async_apply_targets(
        self,
        entity_ids: list[str],
        transition: float,
        *,
        respect_overrides: bool = True,
        skip_unchanged: bool = False,
        state_override: CircadianZoneState | None = None,
    ) -> None:
        """Batch and dispatch circadian targets to active lights with Context tracking."""
        if not entity_ids:
            return

        zone_state = state_override or self.coordinator.data
        if zone_state is None:
            await self.coordinator.async_refresh()
            zone_state = self.coordinator.data
        if zone_state is None:
            return

        batches: dict[
            tuple[int | None, str | None, int | tuple[int, int, int] | None],
            list[str],
        ] = {}

        for light_id in entity_ids:
            state = self.hass.states.get(light_id)
            if state is None or state.state != STATE_ON:
                continue

            supported_modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES)
            can_bright = brightness_supported(supported_modes)

            send_b = can_bright and not (
                respect_overrides and self.brightness_override.get(light_id, False)
            )
            send_k = not (
                respect_overrides and self.kelvin_override.get(light_id, False)
            )
            if not send_b and not send_k:
                continue

            b_val: int | None = zone_state.target_brightness if send_b else None
            if skip_unchanged and b_val is not None:
                cur_b = self._get_brightness_pct(state)
                if (
                    cur_b is not None
                    and abs(cur_b - float(b_val)) <= DRIFT_BRIGHTNESS_TOLERANCE_PCT
                ):
                    b_val = None

            mode_tag: str | None = None
            color_val: int | tuple[int, int, int] | None = None

            if send_k:
                clamped_k = self._clamp_kelvin_for_bulb(
                    state, zone_state.target_kelvin
                )
                if self._supports_color_temp(state):
                    needs_k = True
                    if (
                        skip_unchanged
                        and state.attributes.get(ATTR_COLOR_MODE)
                        == ColorMode.COLOR_TEMP
                    ):
                        cur_k = self._get_kelvin(state)
                        if (
                            cur_k is not None
                            and abs(cur_k - float(clamped_k))
                            <= DRIFT_KELVIN_TOLERANCE
                        ):
                            needs_k = False
                    if needs_k:
                        mode_tag = "kelvin"
                        color_val = clamped_k
                elif self._supports_rgb_family(state):
                    r, g, b = color_util.color_temperature_to_rgb(clamped_k)
                    target_rgb = (int(r), int(g), int(b))
                    needs_rgb = True
                    if skip_unchanged:
                        cur_rgb = state.attributes.get(ATTR_RGB_COLOR)
                        if (
                            isinstance(cur_rgb, (list, tuple))
                            and len(cur_rgb) == 3
                            and all(
                                abs(int(cur_rgb[i]) - target_rgb[i])
                                <= DRIFT_RGB_TOLERANCE
                                for i in range(3)
                            )
                        ):
                            needs_rgb = False
                    if needs_rgb:
                        mode_tag = "rgb"
                        color_val = target_rgb

            if b_val is None and color_val is None:
                continue

            batches.setdefault((b_val, mode_tag, color_val), []).append(light_id)

        if not batches:
            return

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
                target={ATTR_ENTITY_ID: target_ids},
                blocking=False,
                context=ctx,
            )

    async def async_resync_zone(self) -> None:
        """Cancel timers, clear all overrides, and smoothly resync active lights (1.5s)."""
        self.cancel_all_timers()
        self.clear_all_overrides()
        await self.async_apply_targets(
            self.get_active_lights(),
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

        await self.async_apply_targets(
            self.get_active_lights(),
            transition=PERIODIC_DRIFT_TRANSITION,
            respect_overrides=True,
            skip_unchanged=True,
            state_override=zone_state,
        )

    @callback
    def _handle_light_state_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Process light state transitions per the 4-stage transition matrix."""
        entity_id: str | None = event.data.get("entity_id")
        if entity_id is None or entity_id not in self.lights:
            return

        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        now = time.monotonic()

        # 1. Ignore our own service calls
        self._prune_expiring_dict(self._app_context_ids, now)
        if event.context is not None and (
            event.context.id in self._app_context_ids
            or (
                event.context.parent_id is not None
                and event.context.parent_id in self._app_context_ids
            )
        ):
            return

        human = self.is_human_action(event)

        # 2. Transition any -> off (never blocked by settling buffer)
        if new_state is None or new_state.state == STATE_OFF:
            self.brightness_override[entity_id] = False
            self.kelvin_override[entity_id] = False
            self._brightness_override_since[entity_id] = None
            self._kelvin_override_since[entity_id] = None
            self._settling_until.pop(entity_id, None)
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
                self.entry.async_create_task(
                    self.hass,
                    self._async_commit_too_bright(self.coordinator.pre_on_lux),
                )

            if not self.get_active_lights():
                self.coordinator.on_all_lights_off()
            return

        if new_state.state != STATE_ON:
            return

        # 3. Transition off / unavailable / unknown -> on (never blocked by settling buffer)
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
            self._settling_until.pop(entity_id, None)
            self._cancel_bulb_timers(entity_id)

            explicit_scene = self._is_explicit_scene_action(event, entity_id) or (
                self._supports_color_temp(new_state)
                and new_state.attributes.get(ATTR_COLOR_MODE) in RGB_CAPABLE_MODES
            )

            if explicit_scene:
                self.brightness_override[entity_id] = True
                self.kelvin_override[entity_id] = True
                self._brightness_override_since[entity_id] = now
                self._kelvin_override_since[entity_id] = now
                self.coordinator.on_light_turned_on()
                return

            if not human and was_lighting_needed:
                self._last_auto_on[entity_id] = now
                if not other_lights_were_on:
                    self.coordinator.snapshot_pre_on_lux()
            else:
                self._last_auto_on[entity_id] = None
                if human and not was_lighting_needed and not self.coordinator.sleep_mode:
                    self._schedule_upward_lux_dwell(entity_id, now)

            self.coordinator.on_light_turned_on()

            if self.coordinator.adaptive_lighting:
                self.entry.async_create_task(
                    self.hass,
                    self.async_apply_targets(
                        [entity_id],
                        transition=INITIAL_TURN_ON_TRANSITION,
                        respect_overrides=False,
                        skip_unchanged=True,
                    ),
                )
            return

        # 4. Transition on -> on (Attribute Change)
        if not self.coordinator.adaptive_lighting or not human:
            return

        # Explicit user action clears active transition settling; device echoes wait
        if event.context is not None and event.context.user_id is not None:
            self._settling_until.pop(entity_id, None)
        elif now < self._settling_until.get(entity_id, 0.0):
            return

        zone_state = self.coordinator.data
        if zone_state is None:
            return

        color_mode = new_state.attributes.get(ATTR_COLOR_MODE)

        # RGB Accent Detection: suppress Kelvin learning & lock Kelvin override
        if color_mode in RGB_CAPABLE_MODES and (
            self._supports_color_temp(new_state)
            or self._is_rgb_accent(new_state, zone_state.target_kelvin)
        ):
            self.kelvin_override[entity_id] = True
            self._kelvin_override_since[entity_id] = now
            key = (entity_id, "kelvin")
            if key in self._debounce_tasks:
                self._debounce_tasks.pop(key).timer()
            if key in self._dwell_timers:
                self._dwell_timers.pop(key)()

        # Independent Brightness Axis Override
        old_raw_b = old_state.attributes.get(ATTR_BRIGHTNESS)
        new_raw_b = new_state.attributes.get(ATTR_BRIGHTNESS)
        new_brightness_pct = self._get_brightness_pct(new_state)
        brightness_changed = (
            new_brightness_pct is not None and new_raw_b != old_raw_b
        )
        if brightness_changed and (
            abs(new_brightness_pct - float(zone_state.target_brightness))
            > BRIGHTNESS_DEADBAND_PCT
        ):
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
        if color_mode == ColorMode.COLOR_TEMP:
            old_kelvin = self._get_kelvin(old_state)
            new_kelvin = self._get_kelvin(new_state)
            kelvin_changed = new_kelvin is not None and (
                old_kelvin is None or abs(new_kelvin - old_kelvin) > 1.0
            )
            if kelvin_changed:
                expected_k = float(
                    self._clamp_kelvin_for_bulb(new_state, zone_state.target_kelvin)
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

        if key in self._dwell_timers:
            self._dwell_timers.pop(key)()

        if key in self._debounce_tasks:
            existing = self._debounce_tasks.pop(key)
            existing.timer()
            phi_0 = existing.phi_0
            recorded_base = existing.base_value
        else:
            phi_0 = self.coordinator.compute_solar_phase()
            recorded_base = base_value

        @callback
        def _debounce_settled(_now: datetime) -> None:
            settled = self._debounce_tasks.pop(key, None)
            if settled is not None:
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

            self.entry.async_create_task(
                self.hass,
                self._async_commit_curve_point(
                    axis=axis,
                    phi_0=phi_0,
                    base_value=base_value,
                    user_value=user_value,
                ),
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
    def _schedule_upward_lux_dwell(
        self, entity_id: str, turn_on_ts: float
    ) -> None:
        """Snapshot pre-turn-on ambient lux and schedule 120s dwell for upward update."""
        lux_at_turn_on = self.coordinator.get_ambient_lux_before(turn_on_ts)
        if lux_at_turn_on is None or lux_at_turn_on > self.learner.plausibility_gate:
            return

        if entity_id in self._upward_lux_dwell_timers:
            self._upward_lux_dwell_timers.pop(entity_id)()

        @callback
        def _lux_dwell_complete(_now: datetime) -> None:
            self._upward_lux_dwell_timers.pop(entity_id, None)
            if self._is_light_on(entity_id) and not self.coordinator.sleep_mode:
                self.entry.async_create_task(
                    self.hass,
                    self._async_commit_too_dark(lux_at_turn_on),
                )

        self._upward_lux_dwell_timers[entity_id] = async_call_later(
            self.hass, DWELL_TIME_SEC, _lux_dwell_complete
        )

    async def _async_commit_too_dark(self, lux_agg: float) -> None:
        """Commit upward lux threshold update and notify dependent entities."""
        if not self.coordinator.sleep_mode and await self.learner.async_record_too_dark(
            lux_agg
        ):
            self.coordinator.notify_lux_threshold_changed()

    async def _async_commit_too_bright(self, pre_on_lux: float) -> None:
        """Commit downward lux threshold update and notify dependent entities."""
        if (
            not self.coordinator.sleep_mode
            and await self.learner.async_record_too_bright(pre_on_lux)
        ):
            self.coordinator.notify_lux_threshold_changed()