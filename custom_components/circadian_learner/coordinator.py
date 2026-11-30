"""60-second DataUpdateCoordinator computing solar phase, curves, and gatekeeper lux."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import math
import statistics
import time
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AGGREGATION_GEOMEAN,
    AGGREGATION_MEAN,
    AGGREGATION_MEDIAN,
    AGGREGATION_MIN,
    CONF_AGGREGATION,
    CONF_LIGHTS,
    CONF_MAX_BRIGHTNESS,
    CONF_MAX_KELVIN,
    CONF_MIN_BRIGHTNESS,
    CONF_MIN_KELVIN,
    CONF_PHI_1,
    CONF_PHI_2,
    CONF_PHI_3,
    CONF_PHI_4,
    CONF_SENSORS,
    CONF_SLEEP_BRIGHTNESS,
    CONF_SLEEP_KELVIN,
    CONF_ZONE_NAME,
    DEFAULT_AGGREGATION,
    DEFAULT_MAX_BRIGHTNESS,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_BRIGHTNESS,
    DEFAULT_MIN_KELVIN,
    DEFAULT_PHI_1,
    DEFAULT_PHI_2,
    DEFAULT_PHI_3,
    DEFAULT_PHI_4,
    DEFAULT_SLEEP_BRIGHTNESS,
    DEFAULT_SLEEP_KELVIN,
    DOMAIN,
    EPSILON,
    UNLATCH_COOLDOWN_SEC,
    UPDATE_INTERVAL_SEC,
)
from .learner import CircadianLearnerModel

if TYPE_CHECKING:
    from .controller import CircadianZoneController

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class CircadianZoneState:
    """Snapshot of computed circadian targets and gatekeeper status."""

    solar_phase: float
    base_brightness: float
    base_kelvin: float
    target_brightness: int
    target_kelvin: float
    aggregated_lux: float | None
    lighting_needed: bool
    lux_threshold: float


class CircadianZoneCoordinator(DataUpdateCoordinator[CircadianZoneState]):
    """Coordinator calculating normalized solar phase, adaptive curves, and lux gate."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        learner: CircadianLearnerModel,
    ) -> None:
        """Initialize the zone coordinator."""
        cfg = {**entry.data, **entry.options}
        self.entry = entry
        self.learner = learner
        self.zone_name: str = str(cfg[CONF_ZONE_NAME]).strip()
        self.lights: list[str] = list(cfg.get(CONF_LIGHTS, []))
        self.sensors: list[str] = list(cfg.get(CONF_SENSORS, []))
        self.aggregation: str = str(cfg.get(CONF_AGGREGATION, DEFAULT_AGGREGATION))

        self.min_kelvin: int = int(cfg.get(CONF_MIN_KELVIN, DEFAULT_MIN_KELVIN))
        self.max_kelvin: int = int(cfg.get(CONF_MAX_KELVIN, DEFAULT_MAX_KELVIN))
        self.min_brightness: int = int(
            cfg.get(CONF_MIN_BRIGHTNESS, DEFAULT_MIN_BRIGHTNESS)
        )
        self.max_brightness: int = int(
            cfg.get(CONF_MAX_BRIGHTNESS, DEFAULT_MAX_BRIGHTNESS)
        )

        self.phi_1: float = float(cfg.get(CONF_PHI_1, DEFAULT_PHI_1))
        self.phi_2: float = float(cfg.get(CONF_PHI_2, DEFAULT_PHI_2))
        self.phi_3: float = float(cfg.get(CONF_PHI_3, DEFAULT_PHI_3))
        self.phi_4: float = float(cfg.get(CONF_PHI_4, DEFAULT_PHI_4))

        self.sleep_brightness: int = int(
            cfg.get(CONF_SLEEP_BRIGHTNESS, DEFAULT_SLEEP_BRIGHTNESS)
        )
        self.sleep_kelvin: int = int(
            cfg.get(CONF_SLEEP_KELVIN, DEFAULT_SLEEP_KELVIN)
        )

        # Master mode flags (restored by switch entities during platform setup)
        self.adaptive_lighting: bool = True
        self.sleep_mode: bool = False

        # Gatekeeper state
        self._lighting_needed: bool = True
        self._pre_on_lux: float | None = None
        self._last_all_lights_off_ts: float | None = None
        self._unlatch_timer: CALLBACK_TYPE | None = None
        self._unsub_sensors: CALLBACK_TYPE | None = None

        self.controller: CircadianZoneController | None = None
        self._lux_listeners: list[Callable[[], None]] = []

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self.zone_name}",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SEC),
        )

    @property
    def lighting_needed(self) -> bool:
        """Return whether gatekeeper deems lighting needed."""
        return self._lighting_needed

    @property
    def pre_on_lux(self) -> float | None:
        """Return snapshotted ambient lux prior to lighting activation."""
        return self._pre_on_lux

    @property
    def aggregated_lux(self) -> float | None:
        """Compute current aggregated illuminance across available zone sensors."""
        return self._compute_aggregated_lux()

    def register_lux_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register callback invoked when learned lux threshold changes."""
        self._lux_listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._lux_listeners:
                self._lux_listeners.remove(listener)

        return _remove

    @callback
    def notify_lux_threshold_changed(self) -> None:
        """Re-evaluate gatekeeper state and notify number/sensor entities."""
        self.evaluate_lighting_needed()
        for listener in list(self._lux_listeners):
            listener()
        self.async_set_updated_data(self._build_state())

    def async_setup_listeners(self) -> None:
        """Start tracking illuminance sensor state changes and initialize gatekeeper."""
        self._initialize_gatekeeper_state()
        if self.sensors:
            self._unsub_sensors = async_track_state_change_event(
                self.hass,
                self.sensors,
                self._handle_sensor_state_change,
            )

    @callback
    def async_shutdown_listeners(self) -> None:
        """Cancel sensor listeners and unlatch cooldown timers."""
        if self._unsub_sensors is not None:
            self._unsub_sensors()
            self._unsub_sensors = None
        self._cancel_unlatch_timer()

    def _cancel_unlatch_timer(self) -> None:
        """Cancel active 60-second unlatch cooldown timer."""
        if self._unlatch_timer is not None:
            self._unlatch_timer()
            self._unlatch_timer = None

    def _any_zone_light_on(self) -> bool:
        """Return True if any light in this zone currently has state 'on'."""
        for light_id in self.lights:
            state = self.hass.states.get(light_id)
            if state is not None and state.state == STATE_ON:
                return True
        return False

    def _initialize_gatekeeper_state(self) -> None:
        """Initialize lighting_needed state on integration startup."""
        lux = self._compute_aggregated_lux()
        if self._any_zone_light_on():
            self._lighting_needed = True
            self._last_all_lights_off_ts = None
            return

        self._last_all_lights_off_ts = None
        if lux is None or lux < self.learner.lux_threshold:
            if lux is not None:
                self._pre_on_lux = lux
            self._lighting_needed = True
        else:
            self._lighting_needed = False

    @callback
    def _handle_sensor_state_change(self, event: Event) -> None:
        """Re-evaluate gatekeeper whenever any zone illuminance sensor updates."""
        prev = self._lighting_needed
        current = self.evaluate_lighting_needed()
        if current != prev or self.data is not None:
            self.async_set_updated_data(self._build_state())

    @callback
    def snapshot_pre_on_lux(self) -> None:
        """Snapshot current L_agg before an automated turn-on."""
        lux = self._compute_aggregated_lux()
        if lux is not None:
            self._pre_on_lux = lux

    @callback
    def on_light_turned_on(self) -> None:
        """Latch lighting_needed=True immediately when any zone light turns on."""
        self._cancel_unlatch_timer()
        self._last_all_lights_off_ts = None
        if not self._lighting_needed:
            self._lighting_needed = True
        if self.data is not None:
            self.async_set_updated_data(self._build_state())

    @callback
    def on_all_lights_off(self) -> None:
        """Start 60-second unlatch cooldown when all zone lights are off."""
        self._last_all_lights_off_ts = time.monotonic()
        self._cancel_unlatch_timer()

        @callback
        def _cooldown_expired(_now: datetime) -> None:
            self._unlatch_timer = None
            self.evaluate_lighting_needed()
            if self.data is not None:
                self.async_set_updated_data(self._build_state())

        self._unlatch_timer = async_call_later(
            self.hass,
            UNLATCH_COOLDOWN_SEC,
            _cooldown_expired,
        )
        if self.data is not None:
            self.async_set_updated_data(self._build_state())

    @callback
    def evaluate_lighting_needed(self) -> bool:
        """Run the gatekeeper state machine and return updated lighting_needed."""
        if self._any_zone_light_on():
            self._cancel_unlatch_timer()
            self._last_all_lights_off_ts = None
            self._lighting_needed = True
            return True

        lux = self._compute_aggregated_lux()
        lux_th = self.learner.lux_threshold

        # Fail-safe: if all illuminance sensors are unavailable, allow lighting
        if lux is None:
            self._lighting_needed = True
            return True

        if not self._lighting_needed:
            if lux < lux_th:
                self._pre_on_lux = lux
                self._lighting_needed = True
        else:
            cooldown_elapsed = (
                self._last_all_lights_off_ts is None
                or (time.monotonic() - self._last_all_lights_off_ts)
                >= UNLATCH_COOLDOWN_SEC
            )
            unlatch_threshold = lux_th + max(0.5, 0.25 * lux_th)
            if cooldown_elapsed and lux > unlatch_threshold:
                self._lighting_needed = False

        return self._lighting_needed

    def _compute_aggregated_lux(self) -> float | None:
        """Aggregate valid illuminance readings across configured sensors (0.1 lx)."""
        values: list[float] = []
        for sensor_id in self.sensors:
            state = self.hass.states.get(sensor_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            try:
                val = float(state.state)
            except (ValueError, TypeError):
                continue
            if math.isnan(val) or math.isinf(val) or val < 0.0:
                continue
            values.append(val)

        if not values:
            return None

        if self.aggregation == AGGREGATION_MEAN:
            agg = statistics.mean(values)
        elif self.aggregation == AGGREGATION_MEDIAN:
            agg = statistics.median(values)
        elif self.aggregation == AGGREGATION_GEOMEAN:
            if any(v <= 0.0 for v in values):
                agg = 0.0
            else:
                agg = math.exp(sum(math.log(v) for v in values) / len(values))
        else:
            agg = min(values)

        return round(agg, 1)

    def compute_solar_phase(self, now_utc: datetime | None = None) -> float:
        """Compute normalized seasonal solar phase phi(t) in [0, 1)."""
        now = now_utc or dt_util.utcnow()
        sun_state = self.hass.states.get("sun.sun")

        if sun_state is not None and sun_state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            raw_next_dawn = sun_state.attributes.get("next_dawn")
            raw_next_dusk = sun_state.attributes.get("next_dusk")
            next_dawn = self._parse_utc_dt(raw_next_dawn)
            next_dusk = self._parse_utc_dt(raw_next_dusk)

            if next_dawn is not None and next_dusk is not None:
                if next_dusk < next_dawn:
                    # Daytime interval [t_dawn, t_dusk): next_dawn rolled to tomorrow
                    t_dusk = next_dusk
                    t_dawn = next_dawn - timedelta(days=1)
                    span = (t_dusk - t_dawn).total_seconds()
                    if span > 0:
                        elapsed = max(0.0, (now - t_dawn).total_seconds())
                        phi = 0.5 * (elapsed / span)
                        return min(1.0 - EPSILON, max(0.0, phi))
                else:
                    # Nighttime interval [t_dusk, t_next_dawn): next_dusk rolled forward
                    t_dusk = next_dusk - timedelta(days=1)
                    span = (next_dawn - t_dusk).total_seconds()
                    if span > 0:
                        elapsed = max(0.0, (now - t_dusk).total_seconds())
                        phi = 0.5 + 0.5 * (elapsed / span)
                        return min(1.0 - EPSILON, max(0.0, phi))

        # Fallback: local wall-clock midnight fraction
        local_now = dt_util.as_local(now)
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        phi = (local_now - midnight).total_seconds() / 86400.0
        return min(1.0 - EPSILON, max(0.0, phi))

    @staticmethod
    def _parse_utc_dt(value: Any) -> datetime | None:
        """Parse datetime or ISO string into timezone-aware UTC datetime."""
        if isinstance(value, datetime):
            return dt_util.as_utc(value)
        if isinstance(value, str):
            parsed = dt_util.parse_datetime(value)
            if parsed is not None:
                return dt_util.as_utc(parsed)
        return None

    def compute_base_kelvin(self, phi: float) -> float:
        """Evaluate half-sine daytime arch T_base(phi)."""
        t_min = float(self.min_kelvin)
        t_max = float(self.max_kelvin)
        if 0.0 <= phi < 0.5:
            return t_min + (t_max - t_min) * math.sin(2.0 * math.pi * phi)
        return t_min

    def compute_base_brightness(self, phi: float) -> float:
        """Evaluate raised-cosine / Tukey trapezoid B_base(phi)."""
        b_min = float(self.min_brightness)
        b_max = float(self.max_brightness)

        if phi < self.phi_1 or phi >= self.phi_4:
            return b_min
        if self.phi_1 <= phi < self.phi_2:
            span = max(self.phi_2 - self.phi_1, EPSILON)
            return b_min + 0.5 * (b_max - b_min) * (
                1.0 - math.cos(math.pi * (phi - self.phi_1) / span)
            )
        if self.phi_2 <= phi < self.phi_3:
            return b_max
        span = max(self.phi_4 - self.phi_3, EPSILON)
        return b_min + 0.5 * (b_max - b_min) * (
            1.0 + math.cos(math.pi * (phi - self.phi_3) / span)
        )

    def _build_state(self) -> CircadianZoneState:
        """Compute full zone target snapshot at current solar phase."""
        phi = self.compute_solar_phase()
        base_b = self.compute_base_brightness(phi)
        base_k = self.compute_base_kelvin(phi)

        if self.sleep_mode:
            target_b = int(min(100, max(1, self.sleep_brightness)))
            target_k = float(self.sleep_kelvin)
        else:
            delta_b = self.learner.predict_brightness_delta(phi)
            delta_k = self.learner.predict_kelvin_delta(phi)
            target_b = int(min(100, max(1, round(base_b + delta_b))))
            target_k = float(
                min(self.max_kelvin, max(self.min_kelvin, base_k + delta_k))
            )

        lux = self.evaluate_lighting_needed() and self._compute_aggregated_lux()
        if lux is None:
            lux = self._compute_aggregated_lux()

        return CircadianZoneState(
            solar_phase=phi,
            base_brightness=base_b,
            base_kelvin=base_k,
            target_brightness=target_b,
            target_kelvin=target_k,
            aggregated_lux=lux,
            lighting_needed=self._lighting_needed,
            lux_threshold=self.learner.lux_threshold,
        )

    async def _async_update_data(self) -> CircadianZoneState:
        """Periodic 60-second update calculating targets and triggering drift sync."""
        state = self._build_state()
        if self.controller is not None:
            await self.controller.async_periodic_tick(state)
        return state