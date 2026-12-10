"""Build the base/adapted curve payload consumed by the dashboard card."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import CURVE_SAMPLES

if TYPE_CHECKING:
    from . import CircadianZoneRuntime
    from .coordinator import CircadianZoneCoordinator
    from .learner import OverridePoint

MS_PER_DAY = 86_400_000


@dataclass(slots=True, frozen=True)
class SolarAnchors:
    """Dawn/dusk boundaries (epoch ms) used to map solar phase to clock time.

    Phase 0.0 = dawn, 0.5 = dusk, 1.0 = next dawn. Mirrors the primary branch of
    CircadianZoneCoordinator.compute_solar_phase.
    """

    prev_dusk: int
    dawn: int
    dusk: int
    next_dawn: int

    def phase_at(self, ts: int) -> float:
        """Return solar phase for a timestamp within the anchors' local day."""
        if self.dawn <= ts < self.dusk:
            return 0.5 * (ts - self.dawn) / (self.dusk - self.dawn)
        if ts >= self.dusk:
            return 0.5 + 0.5 * (ts - self.dusk) / (self.next_dawn - self.dusk)
        return 0.5 + 0.5 * (ts - self.prev_dusk) / (self.dawn - self.prev_dusk)

    def times_for_phase(self, phi: float) -> list[int]:
        """Return every clock time (epoch ms) at which the given phase occurs."""
        if phi < 0.5:
            return [round(self.dawn + 2.0 * phi * (self.dusk - self.dawn))]
        frac = 2.0 * phi - 1.0
        return [
            round(self.prev_dusk + frac * (self.dawn - self.prev_dusk)),
            round(self.dusk + frac * (self.next_dawn - self.dusk)),
        ]


def _to_ms(value: datetime) -> int:
    return round(value.timestamp() * 1000)


def _solar_anchors(
    coordinator: CircadianZoneCoordinator, day: Any
) -> SolarAnchors | None:
    """Look up dawn/dusk around the given local date; None in polar day/night."""
    hass = coordinator.hass
    prev_dusk = get_astral_event_date(hass, "dusk", day - timedelta(days=1))
    dawn = get_astral_event_date(hass, "dawn", day)
    dusk = get_astral_event_date(hass, "dusk", day)
    next_dawn = get_astral_event_date(hass, "dawn", day + timedelta(days=1))
    if None in (prev_dusk, dawn, dusk, next_dawn):
        return None
    if not prev_dusk < dawn < dusk < next_dawn:
        return None
    return SolarAnchors(
        prev_dusk=_to_ms(prev_dusk),
        dawn=_to_ms(dawn),
        dusk=_to_ms(dusk),
        next_dawn=_to_ms(next_dawn),
    )


def _interp_circular(table: list[float], phi: float) -> float:
    """Linearly interpolate a table sampled at i/n for i in 0..n (table[n] == table[0])."""
    n = len(table) - 1
    pos = (phi % 1.0) * n
    i = min(int(pos), n - 1)
    frac = pos - i
    return table[i] + (table[i + 1] - table[i]) * frac


def _sample(
    coordinator: CircadianZoneCoordinator,
    phases: list[float],
    delta_b: list[float],
    delta_k: list[float],
) -> dict[str, list[float]]:
    """Evaluate base and adapted curves at each phase using precomputed deltas."""
    base_b: list[float] = []
    adapted_b: list[float] = []
    base_k: list[float] = []
    adapted_k: list[float] = []
    for phi, d_b, d_k in zip(phases, delta_b, delta_k, strict=True):
        b = coordinator.compute_base_brightness(phi)
        k = coordinator.compute_base_kelvin(phi)
        base_b.append(round(b, 2))
        adapted_b.append(round(coordinator.compute_adapted_brightness(phi, b, d_b), 2))
        base_k.append(round(k))
        adapted_k.append(round(coordinator.compute_adapted_kelvin(phi, k, d_k)))
    return {
        "base_brightness": base_b,
        "adapted_brightness": adapted_b,
        "base_kelvin": base_k,
        "adapted_kelvin": adapted_k,
    }


def _points(
    points: list[OverridePoint],
    base_fn: Any,
    times_fn: Any,
    day_start: int,
    day_end: int,
) -> list[dict[str, Any]]:
    """Serialize override points with their absolute value and clock times today."""
    result = []
    for pt in points:
        result.append(
            {
                "phi": round(pt.phi, 5),
                "delta": round(pt.delta, 2),
                "weight": round(pt.weight, 4),
                "value": round(base_fn(pt.phi) + pt.delta, 2),
                "times": [t for t in times_fn(pt.phi) if day_start <= t < day_end],
            }
        )
    return result


async def async_build_curve_payload(
    hass: HomeAssistant, runtime: CircadianZoneRuntime
) -> dict[str, Any]:
    """Build the payload; astral lookups run in the loop, sampling in an executor."""
    coordinator = runtime.coordinator
    now = dt_util.utcnow()
    local_now = dt_util.as_local(now)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = _to_ms(midnight)
    # Not always 24h: DST transition days are 23h or 25h long.
    day_end = _to_ms(dt_util.start_of_local_day(midnight.date() + timedelta(days=1)))
    anchors = _solar_anchors(coordinator, midnight.date())
    now_phase = coordinator.compute_solar_phase(now)

    return await hass.async_add_executor_job(
        _build_curve_payload, runtime, now, now_phase, day_start, day_end, anchors
    )


def _build_curve_payload(
    runtime: CircadianZoneRuntime,
    now: datetime,
    now_phase: float,
    day_start: int,
    day_end: int,
    anchors: SolarAnchors | None,
) -> dict[str, Any]:
    """Sample curves and serialize override points (CPU-bound, no HA state access).

    The learner replaces its point lists instead of mutating them, so reading them
    from a worker thread sees a consistent snapshot.
    """
    coordinator = runtime.coordinator
    learner = runtime.learner

    if anchors is not None:
        phase_at = anchors.phase_at
        times_for_phase = anchors.times_for_phase
    else:
        # Polar fallback, same as compute_solar_phase: linear phase over the day.
        def phase_at(ts: int) -> float:
            return (ts - day_start) / (day_end - day_start)

        def times_for_phase(phi: float) -> list[int]:
            return [round(day_start + phi * (day_end - day_start))]

    n = CURVE_SAMPLES
    phase_grid = [i / n for i in range(n + 1)]
    # Kernel regression is the expensive part: evaluate it once on the phase grid
    # and interpolate for the time grid (grid step ~5 min << kernel sigma).
    delta_b = [learner.predict_brightness_delta(phi) for phi in phase_grid]
    delta_k = [learner.predict_kelvin_delta(phi) for phi in phase_grid]

    step = (day_end - day_start) / n
    time_grid = [round(day_start + i * step) for i in range(n + 1)]
    time_phase = [min(1.0, max(0.0, phase_at(t))) for t in time_grid]
    time_delta_b = [_interp_circular(delta_b, phi) for phi in time_phase]
    time_delta_k = [_interp_circular(delta_k, phi) for phi in time_phase]

    return {
        "entry_id": runtime.entry.entry_id,
        "zone_name": coordinator.zone_name,
        "generated_at": _to_ms(now),
        "day_start": day_start,
        "day_end": day_end,
        "anchors": (
            None
            if anchors is None
            else {
                "prev_dusk": anchors.prev_dusk,
                "dawn": anchors.dawn,
                "dusk": anchors.dusk,
                "next_dawn": anchors.next_dawn,
            }
        ),
        "now": {"ts": _to_ms(now), "phase": round(now_phase, 5)},
        "config": {
            "min_brightness": coordinator.min_brightness,
            "max_brightness": coordinator.max_brightness,
            "min_kelvin": coordinator.min_kelvin,
            "max_kelvin": coordinator.max_kelvin,
            "phi": [
                coordinator.phi_1,
                coordinator.phi_2,
                coordinator.phi_3,
                coordinator.phi_4,
            ],
            "spread_minutes": learner.spread_minutes,
            "learning_rate": learner.learning_rate,
            "damping_c": learner.damping_c,
        },
        "state": {
            "lux_threshold": learner.lux_threshold,
            "adaptive_lighting": coordinator.adaptive_lighting,
            "sleep_mode": coordinator.sleep_mode,
        },
        "phase_grid": {
            "x": phase_grid,
            **_sample(coordinator, phase_grid, delta_b, delta_k),
        },
        "time_grid": {
            "x": time_grid,
            "phase": [round(p, 5) for p in time_phase],
            **_sample(coordinator, time_phase, time_delta_b, time_delta_k),
        },
        "brightness_points": _points(
            learner.brightness_overrides,
            coordinator.compute_base_brightness,
            times_for_phase,
            day_start,
            day_end,
        ),
        "kelvin_points": _points(
            learner.kelvin_overrides,
            coordinator.compute_base_kelvin,
            times_for_phase,
            day_start,
            day_end,
        ),
    }
