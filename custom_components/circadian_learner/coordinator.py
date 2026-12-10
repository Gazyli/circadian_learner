"""60-second DataUpdateCoordinator computing solar phase, curves, and gatekeeper lux."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import math
import statistics
import time
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AGGREGATION_GEOMEAN,
    AGGREGATION_MEAN,
    AGGREGATION_MEDIAN,
    CONF_AGGREGATION,
    CONF_LATCH_ENTITIES,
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
    DARK_CONFIRM_SEC,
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
    MIN_UNLATCH_SETTLE_SEC,
    SENSOR_POST_OFF_MARGIN_SEC,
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
        # Uncontrolled lights that can hold lighting_needed ON (never OFF)
        self.latch_entities: list[str] = [
            eid
            for eid in cfg.get(CONF_LATCH_ENTITIES, [])
            if eid not in self.lights
        ]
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

        self.adaptive_lighting: bool = True
        self.sleep_mode: bool = False

        self._lighting_needed: bool = True
        self._pre_on_lux: float | None = None
        self._last_all_lights_off_ts: float | None = None
        self._dark_since_ts: float | None = None
        self._sensor_last_updated: dict[str, float] = {}
        self._lux_history: deque[tuple[float, float]] = deque(maxlen=8)
        self._unlatch_timer: CALLBACK_TYPE | None = None
        self._dark_confirm_timer: CALLBACK_TYPE | None = None
        self._unsub_sensors: CALLBACK_TYPE | None = None
        self._unsub_latch_entities: CALLBACK_TYPE | None = None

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
    def unlatch_threshold(self) -> float:
        """Return current hysteresis unlatch threshold in lux."""
        lux_th = self.learner.lux_threshold
        return lux_th + max(0.5, 0.25 * lux_th)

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
    def _async_push_state(self) -> None:
        """Update cached state and notify listeners without resetting the 60s refresh timer."""
        self.data = self._build_state()
        self.async_update_listeners()

    @callback
    def notify_lux_threshold_changed(self) -> None:
        """Re-evaluate gatekeeper state immediately after threshold edit/learning."""
        self._cancel_dark_confirm_timer()
        self.evaluate_lighting_needed(immediate=True)
        for listener in list(self._lux_listeners):
            listener()
        self._async_push_state()

    def async_setup_listeners(self) -> None:
        """Start tracking illuminance sensor state changes and initialize gatekeeper."""
        self._initialize_gatekeeper_state()
        if self.sensors:
            self._unsub_sensors = async_track_state_change_event(
                self.hass,
                self.sensors,
                self._handle_sensor_state_change,
            )
        if self.latch_entities:
            self._unsub_latch_entities = async_track_state_change_event(
                self.hass,
                self.latch_entities,
                self._handle_latch_entity_state_change,
            )

    @callback
    def async_shutdown_listeners(self) -> None:
        """Cancel sensor listeners and gatekeeper timers."""
        if self._unsub_sensors is not None:
            self._unsub_sensors()
            self._unsub_sensors = None
        if self._unsub_latch_entities is not None:
            self._unsub_latch_entities()
            self._unsub_latch_entities = None
        self._cancel_unlatch_timer()
        self._cancel_dark_confirm_timer()

    def _cancel_unlatch_timer(self) -> None:
        """Cancel active post-off unlatch timer."""
        if self._unlatch_timer is not None:
            self._unlatch_timer()
            self._unlatch_timer = None

    def _cancel_dark_confirm_timer(self) -> None:
        """Cancel active dark-confirmation timer."""
        if self._dark_confirm_timer is not None:
            self._dark_confirm_timer()
            self._dark_confirm_timer = None
        self._dark_since_ts = None

    def _any_zone_light_on(self) -> bool:
        """Return True if any light in this zone currently has state 'on'."""
        for light_id in self.lights:
            state = self.hass.states.get(light_id)
            if state is not None and state.state == STATE_ON:
                return True
        return False

    def _any_latch_entity_on(self) -> bool:
        """Return True if any extra latch-holding entity currently has state 'on'."""
        for entity_id in self.latch_entities:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == STATE_ON:
                return True
        return False

    @property
    def latch_entity_holding(self) -> bool:
        """Return True when an extra latch entity is currently holding lighting_needed ON."""
        return self._lighting_needed and self._any_latch_entity_on()

    @callback
    def _handle_latch_entity_state_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Hold lighting_needed ON while an uncontrolled latch entity is on.

        Unlike zone lights these entities only hold the ON state: while
        lighting_needed is OFF the dark-transition check keeps running, since
        an extra light can only raise sensor readings.
        """
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        was_on = old_state is not None and old_state.state == STATE_ON
        is_on = new_state is not None and new_state.state == STATE_ON
        if was_on == is_on:
            return

        if is_on:
            if self._lighting_needed:
                self._cancel_unlatch_timer()
                self._last_all_lights_off_ts = None
        elif not self._any_zone_light_on() and not self._any_latch_entity_on():
            # Last holder went off: run the same settle/cooldown as zone lights
            self.on_all_lights_off()
            return

        if self.data is not None:
            self._async_push_state()

    def _record_ambient_sample(self, now: float, lux: float | None) -> None:
        """Store off-state ambient lux readings for clean pre-turn-on snapshots."""
        if lux is not None and not self._any_zone_light_on():
            self._lux_history.append((now, lux))

    def get_ambient_lux_before(self, cutoff_ts: float) -> float | None:
        """Return the latest off-state ambient lux recorded >=2s before cutoff_ts."""
        for ts, lux in reversed(self._lux_history):
            if ts <= cutoff_ts - 2.0:
                return lux
        if self._lux_history:
            return self._lux_history[0][1]
        return self._compute_aggregated_lux()

    def _initialize_gatekeeper_state(self) -> None:
        """Initialize lighting_needed state on integration startup."""
        now = time.monotonic()
        lux = self._compute_aggregated_lux()
        self._record_ambient_sample(now, lux)

        if self._any_zone_light_on() or self._any_latch_entity_on():
            # Can't tell ambient from self-blinding at startup: fail-safe ON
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
    def _handle_sensor_state_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Fast-path gatekeeper evaluation on ~4s illuminance sensor updates."""
        now = time.monotonic()
        entity_id = event.data.get("entity_id")
        if entity_id:
            self._sensor_last_updated[entity_id] = now

        prev_needed = self._lighting_needed
        prev_lux = self.data.aggregated_lux if self.data is not None else None

        self.evaluate_lighting_needed(now=now)
        new_lux = self._compute_aggregated_lux()

        if self.data is None:
            self._async_push_state()
            return

        if (
            self._lighting_needed != prev_needed
            or new_lux != prev_lux
            or self.data.lux_threshold != self.learner.lux_threshold
        ):
            self.data = replace(
                self.data,
                aggregated_lux=new_lux,
                lighting_needed=self._lighting_needed,
                lux_threshold=self.learner.lux_threshold,
            )
            self.async_update_listeners()

    @callback
    def snapshot_pre_on_lux(self) -> None:
        """Snapshot clean pre-turn-on ambient lux before an automated turn-on."""
        lux = self.get_ambient_lux_before(time.monotonic())
        if lux is not None:
            self._pre_on_lux = lux

    @callback
    def on_light_turned_on(self) -> None:
        """Sample-and-hold current gatekeeper state while any zone light is on."""
        self._cancel_unlatch_timer()
        self._cancel_dark_confirm_timer()
        self._last_all_lights_off_ts = None
        if self.data is not None:
            self._async_push_state()

    @callback
    def on_all_lights_off(self) -> None:
        """Start freshness-aware unlatch cooldown only if lighting_needed is True."""
        self._cancel_unlatch_timer()
        self._cancel_dark_confirm_timer()

        if self._lighting_needed and self._any_latch_entity_on():
            # A latch entity keeps holding; its own off-transition starts the cooldown
            self._last_all_lights_off_ts = None
            if self.data is not None:
                self._async_push_state()
            return

        if not self._lighting_needed:
            self._last_all_lights_off_ts = None
            self._pre_on_lux = None
            self.evaluate_lighting_needed(immediate=True)
            if self.data is not None:
                self._async_push_state()
            return

        self._last_all_lights_off_ts = time.monotonic()

        @callback
        def _settle_check(_now: datetime) -> None:
            self._unlatch_timer = None
            self.evaluate_lighting_needed()
            if (
                self._lighting_needed
                and self._last_all_lights_off_ts is not None
                and (time.monotonic() - self._last_all_lights_off_ts)
                < UNLATCH_COOLDOWN_SEC
            ):
                remaining = max(
                    1.0,
                    UNLATCH_COOLDOWN_SEC
                    - (time.monotonic() - self._last_all_lights_off_ts),
                )
                self._unlatch_timer = async_call_later(
                    self.hass, remaining, _settle_check
                )
            if self.data is not None:
                self._async_push_state()

        self._unlatch_timer = async_call_later(
            self.hass,
            MIN_UNLATCH_SETTLE_SEC,
            _settle_check,
        )
        if self.data is not None:
            self._async_push_state()

    def _available_sensors(self) -> list[str]:
        """Return configured sensors currently reporting valid numeric values."""
        valid: list[str] = []
        for sensor_id in self.sensors:
            state = self.hass.states.get(sensor_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            try:
                val = float(state.state)
            except (ValueError, TypeError):
                continue
            if not (math.isnan(val) or math.isinf(val) or val < 0.0):
                valid.append(sensor_id)
        return valid

    def _is_unlatch_ready(self, now: float) -> bool:
        """Return True once post-off sensor readings have settled."""
        off_ts = self._last_all_lights_off_ts
        if off_ts is None:
            return True

        elapsed = now - off_ts
        if elapsed >= UNLATCH_COOLDOWN_SEC:
            return True
        if elapsed < MIN_UNLATCH_SETTLE_SEC:
            return False

        available = self._available_sensors()
        if not available:
            return False

        fresh_cutoff = off_ts + SENSOR_POST_OFF_MARGIN_SEC
        return all(
            self._sensor_last_updated.get(sid, 0.0) >= fresh_cutoff
            for sid in available
        )

    @callback
    def evaluate_lighting_needed(
        self, *, immediate: bool = False, now: float | None = None
    ) -> bool:
        """Run the gatekeeper state machine and return updated lighting_needed."""
        ts = now if now is not None else time.monotonic()

        if self._any_zone_light_on() or self.latch_entity_holding:
            self._cancel_unlatch_timer()
            self._cancel_dark_confirm_timer()
            self._last_all_lights_off_ts = None
            return self._lighting_needed

        lux = self._compute_aggregated_lux()
        self._record_ambient_sample(ts, lux)
        lux_th = self.learner.lux_threshold

        # Fail-safe: if all illuminance sensors are unavailable, allow lighting
        if lux is None:
            self._cancel_dark_confirm_timer()
            self._lighting_needed = True
            return True

        if not self._lighting_needed:
            if lux < lux_th:
                if immediate:
                    self._cancel_dark_confirm_timer()
                    self._pre_on_lux = lux
                    self._lighting_needed = True
                elif self._dark_since_ts is None:
                    self._dark_since_ts = ts

                    @callback
                    def _confirm_dark(_dt: datetime) -> None:
                        self._dark_confirm_timer = None
                        self.evaluate_lighting_needed()
                        if self.data is not None:
                            self._async_push_state()

                    self._dark_confirm_timer = async_call_later(
                        self.hass, DARK_CONFIRM_SEC, _confirm_dark
                    )
                elif (ts - self._dark_since_ts) >= DARK_CONFIRM_SEC:
                    self._cancel_dark_confirm_timer()
                    self._pre_on_lux = lux
                    self._lighting_needed = True
            else:
                self._cancel_dark_confirm_timer()
        else:
            self._cancel_dark_confirm_timer()
            if self._is_unlatch_ready(ts) and lux > self.unlatch_threshold:
                self._lighting_needed = False
                self._pre_on_lux = None
                self._last_all_lights_off_ts = None
                self._cancel_unlatch_timer()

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
            agg = math.expm1(sum(math.log1p(v) for v in values) / len(values))
        else:
            agg = min(values)

        return round(agg, 1)

    def compute_solar_phase(self, now_utc: datetime | None = None) -> float:
        """Compute normalized seasonal solar phase phi(t) in [0, 1)."""
        now = now_utc or dt_util.utcnow()
        local_now = dt_util.as_local(now)
        today = local_now.date()

        t_dawn = get_astral_event_date(self.hass, "dawn", today)
        t_dusk = get_astral_event_date(self.hass, "dusk", today)

        if t_dawn is not None and t_dusk is not None and t_dawn < t_dusk:
            if t_dawn <= now < t_dusk:
                span = (t_dusk - t_dawn).total_seconds()
                if span > 0:
                    phi = 0.5 * ((now - t_dawn).total_seconds() / span)
                    return min(0.5 - EPSILON, max(0.0, phi))
            elif now >= t_dusk:
                next_dawn = get_astral_event_date(
                    self.hass, "dawn", today + timedelta(days=1)
                )
                if next_dawn is not None and next_dawn > t_dusk:
                    span = (next_dawn - t_dusk).total_seconds()
                    if span > 0:
                        phi = 0.5 + 0.5 * ((now - t_dusk).total_seconds() / span)
                        return min(1.0 - EPSILON, max(0.5, phi))
            else:
                prev_dusk = get_astral_event_date(
                    self.hass, "dusk", today - timedelta(days=1)
                )
                if prev_dusk is not None and t_dawn > prev_dusk:
                    span = (t_dawn - prev_dusk).total_seconds()
                    if span > 0:
                        phi = 0.5 + 0.5 * ((now - prev_dusk).total_seconds() / span)
                        return min(1.0 - EPSILON, max(0.5, phi))

        sun_state = self.hass.states.get("sun.sun")
        if sun_state is not None and sun_state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            next_dawn = self._parse_utc_dt(sun_state.attributes.get("next_dawn"))
            next_dusk = self._parse_utc_dt(sun_state.attributes.get("next_dusk"))

            if next_dawn is not None and next_dusk is not None:
                if next_dusk < next_dawn:
                    dusk_dt = next_dusk
                    dawn_dt = next_dawn - timedelta(days=1)
                    span = (dusk_dt - dawn_dt).total_seconds()
                    if span > 0:
                        elapsed = max(0.0, (now - dawn_dt).total_seconds())
                        phi = 0.5 * (elapsed / span)
                        return min(0.5 - EPSILON, max(0.0, phi))
                else:
                    dusk_dt = next_dusk - timedelta(days=1)
                    span = (next_dawn - dusk_dt).total_seconds()
                    if span > 0:
                        elapsed = max(0.0, (now - dusk_dt).total_seconds())
                        phi = 0.5 + 0.5 * (elapsed / span)
                        return min(1.0 - EPSILON, max(0.5, phi))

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

    def compute_adapted_brightness(
        self, phi: float, base: float | None = None, delta: float | None = None
    ) -> float:
        """Return learned brightness target (base + kernel delta), clamped to 1..100."""
        if base is None:
            base = self.compute_base_brightness(phi)
        if delta is None:
            delta = self.learner.predict_brightness_delta(phi)
        return min(100.0, max(1.0, base + delta))

    def compute_adapted_kelvin(
        self, phi: float, base: float | None = None, delta: float | None = None
    ) -> float:
        """Return learned Kelvin target (base + kernel delta), clamped to zone range."""
        if base is None:
            base = self.compute_base_kelvin(phi)
        if delta is None:
            delta = self.learner.predict_kelvin_delta(phi)
        return float(min(self.max_kelvin, max(self.min_kelvin, base + delta)))

    def _build_state(self) -> CircadianZoneState:
        """Compute full zone target snapshot at current solar phase."""
        phi = self.compute_solar_phase()
        base_b = self.compute_base_brightness(phi)
        base_k = self.compute_base_kelvin(phi)

        if self.sleep_mode:
            target_b = int(min(100, max(1, self.sleep_brightness)))
            target_k = float(self.sleep_kelvin)
        else:
            target_b = int(round(self.compute_adapted_brightness(phi, base_b)))
            target_k = self.compute_adapted_kelvin(phi, base_k)

        self.evaluate_lighting_needed()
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