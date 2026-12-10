"""Bucketless Gaussian kernel curve learner and gatekeeper lux threshold learner."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_LUX_THRESHOLD,
    DEFAULT_PROFILE,
    DROPOUT_WEIGHT_MIN,
    EPSILON,
    MAX_LUX_THRESHOLD,
    MAX_STORED_POINTS,
    MIN_LUX_THRESHOLD,
    PLAUSIBILITY_GATE_MULTIPLIER,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    signal_learner_updated,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class OverridePoint:
    """Single learned circular-phase override observation."""

    phi: float
    delta: float
    weight: float = 1.0

    def to_dict(self) -> dict[str, float]:
        """Serialize to JSON-compatible dictionary."""
        return {
            "phi": round(self.phi, 5),
            "delta": round(self.delta, 2),
            "weight": round(self.weight, 6),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OverridePoint:
        """Deserialize from stored dictionary."""
        return cls(
            phi=float(data["phi"]) % 1.0,
            delta=float(data["delta"]),
            weight=float(data.get("weight", 1.0)),
        )


def circular_distance(phi_a: float, phi_b: float) -> float:
    """Compute shortest circular distance on [0, 1)."""
    diff = abs((phi_a % 1.0) - (phi_b % 1.0))
    return min(diff, 1.0 - diff)


def gaussian_kernel(distance: float, sigma: float) -> float:
    """Evaluate Gaussian kernel K_sigma(d)."""
    safe_sigma = max(sigma, EPSILON)
    return math.exp(-(distance * distance) / (2.0 * safe_sigma * safe_sigma))


class CircadianLearnerModel:
    """Manages independent brightness/Kelvin override kernels and lux threshold EMA."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        spread_minutes: float,
        learning_rate: float,
        damping_c: float,
    ) -> None:
        """Initialize the learner state and backing Home Assistant Store."""
        self.hass = hass
        self.entry_id = entry_id
        self.spread_minutes = float(spread_minutes)
        self.learning_rate = float(learning_rate)
        self.damping_c = float(damping_c)

        self._store: Store[dict[str, Any]] = Store(
            hass,
            version=STORAGE_VERSION,
            key=f"{STORAGE_KEY_PREFIX}.{entry_id}",
        )

        self.profile: str = DEFAULT_PROFILE
        self.lux_threshold: float = DEFAULT_LUX_THRESHOLD
        self.brightness_overrides: list[OverridePoint] = []
        self.kelvin_overrides: list[OverridePoint] = []

    @property
    def sigma(self) -> float:
        """Return normalized solar phase kernel bandwidth sigma."""
        return self.spread_minutes / 1440.0

    @property
    def brightness_points_count(self) -> int:
        """Return number of stored brightness override points."""
        return len(self.brightness_overrides)

    @property
    def kelvin_points_count(self) -> int:
        """Return number of stored Kelvin override points."""
        return len(self.kelvin_overrides)

    @callback
    def _serialize_state(self) -> dict[str, Any]:
        """Return JSON-serializable snapshot of current learner state."""
        return {
            "profile": self.profile,
            "lux_threshold": round(self.lux_threshold, 1),
            "brightness_overrides": [
                pt.to_dict() for pt in self.brightness_overrides
            ],
            "kelvin_overrides": [pt.to_dict() for pt in self.kelvin_overrides],
        }

    async def async_load(self) -> None:
        """Load persisted curves and lux threshold from .storage."""
        stored = await self._store.async_load()
        if not stored:
            return

        self.profile = str(stored.get("profile", DEFAULT_PROFILE))
        raw_lux = float(stored.get("lux_threshold", DEFAULT_LUX_THRESHOLD))
        self.lux_threshold = round(
            min(MAX_LUX_THRESHOLD, max(MIN_LUX_THRESHOLD, raw_lux)), 1
        )

        self.brightness_overrides = [
            OverridePoint.from_dict(item)
            for item in stored.get("brightness_overrides", [])
            if isinstance(item, dict) and "phi" in item and "delta" in item
        ]
        self.kelvin_overrides = [
            OverridePoint.from_dict(item)
            for item in stored.get("kelvin_overrides", [])
            if isinstance(item, dict) and "phi" in item and "delta" in item
        ]

    @callback
    def async_notify_changed(self) -> None:
        """Tell listeners (e.g. the dashboard card) that learned state changed."""
        async_dispatcher_send(self.hass, signal_learner_updated(self.entry_id))

    async def async_save(self) -> None:
        """Persist current learner state immediately to .storage."""
        await self._store.async_save(self._serialize_state())
        self.async_notify_changed()

    async def async_flush(self) -> None:
        """Flush any pending delayed save before entry unload."""
        await self.async_save()

    def _predict_delta(self, phi: float, points: list[OverridePoint]) -> float:
        """Compute confidence-damped Nadaraya-Watson circular regression estimate."""
        if not points:
            return 0.0

        sigma = self.sigma
        total_weight = 0.0
        weighted_delta_sum = 0.0

        for pt in points:
            wk = pt.weight * gaussian_kernel(circular_distance(phi, pt.phi), sigma)
            total_weight += wk
            weighted_delta_sum += wk * pt.delta

        if total_weight <= EPSILON:
            return 0.0

        damping = total_weight / (self.damping_c + total_weight)
        return damping * (weighted_delta_sum / (total_weight + EPSILON))

    def predict_brightness_delta(self, phi: float) -> float:
        """Return predicted brightness percentage delta at phase phi."""
        return self._predict_delta(phi, self.brightness_overrides)

    def predict_kelvin_delta(self, phi: float) -> float:
        """Return predicted color temperature Kelvin delta at phase phi."""
        return self._predict_delta(phi, self.kelvin_overrides)

    def _commit_point(
        self,
        points: list[OverridePoint],
        phi_new: float,
        delta_new: float,
        num_bulbs: int,
    ) -> list[OverridePoint]:
        """Apply local neighborhood decay, dropout pruning, append, and 500-point cap."""
        sigma = self.sigma
        gamma = self.learning_rate
        phi_norm = phi_new % 1.0
        scale = float(max(1, num_bulbs))
        init_weight = 1.0 / scale
        min_weight = min(DROPOUT_WEIGHT_MIN, 0.5 * init_weight)

        surviving: list[OverridePoint] = []
        for pt in points:
            k_val = gaussian_kernel(circular_distance(phi_norm, pt.phi), sigma)
            new_weight = pt.weight * (1.0 - (gamma * k_val) / scale)
            if new_weight >= min_weight:
                surviving.append(
                    OverridePoint(phi=pt.phi, delta=pt.delta, weight=new_weight)
                )

        surviving.append(
            OverridePoint(
                phi=round(phi_norm, 5),
                delta=round(delta_new, 2),
                weight=init_weight,
            )
        )

        if len(surviving) > MAX_STORED_POINTS:
            indexed = list(enumerate(surviving))
            indexed.sort(key=lambda pair: (pair[1].weight, pair[0]), reverse=True)
            surviving = [pair[1] for pair in indexed[:MAX_STORED_POINTS]]

        return surviving

    async def async_record_brightness_override(
        self,
        phi_0: float,
        base_brightness: float,
        user_brightness: float,
        num_bulbs: int,
    ) -> None:
        """Commit a settled, dwell-verified brightness override observation."""
        delta_new = user_brightness - base_brightness
        self.brightness_overrides = self._commit_point(
            self.brightness_overrides, phi_0, delta_new, num_bulbs
        )
        _LOGGER.debug(
            "[%s] Recorded brightness override: phi=%.5f, delta=%.2f (count=%d)",
            self.entry_id,
            phi_0,
            delta_new,
            len(self.brightness_overrides),
        )
        await self.async_save()

    async def async_record_kelvin_override(
        self,
        phi_0: float,
        base_kelvin: float,
        user_kelvin: float,
        num_bulbs: int,
    ) -> None:
        """Commit a settled, dwell-verified Kelvin override observation."""
        delta_new = user_kelvin - base_kelvin
        self.kelvin_overrides = self._commit_point(
            self.kelvin_overrides, phi_0, delta_new, num_bulbs
        )
        _LOGGER.debug(
            "[%s] Recorded Kelvin override: phi=%.5f, delta=%.2f (count=%d)",
            self.entry_id,
            phi_0,
            delta_new,
            len(self.kelvin_overrides),
        )
        await self.async_save()

    @staticmethod
    def _lux_margin(lux: float) -> float:
        """Compute proportional margin Delta_L(L) = max(0.2, 0.15 * L)."""
        return max(0.2, 0.15 * lux)

    @property
    def plausibility_gate(self) -> float:
        """Return upper lux plausibility gate L_gate = max(L_th + 1.0, 2.0 * L_th)."""
        return max(
            self.lux_threshold + 1.0,
            PLAUSIBILITY_GATE_MULTIPLIER * self.lux_threshold,
        )

    async def async_set_lux_threshold(self, value: float) -> float:
        """Manually set and persist lux threshold from UI/number entity."""
        self.lux_threshold = round(
            min(MAX_LUX_THRESHOLD, max(MIN_LUX_THRESHOLD, float(value))), 1
        )
        self._store.async_delay_save(self._serialize_state, 2.0)
        self.async_notify_changed()
        return self.lux_threshold

    async def async_record_too_dark(self, lux_agg: float) -> bool:
        """Apply upward EMA step when human turns light on while lighting_needed=OFF."""
        if lux_agg > self.plausibility_gate:
            _LOGGER.debug(
                "[%s] Ignoring upward lux update: L_agg=%.1f > L_gate=%.1f",
                self.entry_id,
                lux_agg,
                self.plausibility_gate,
            )
            return False

        target = min(MAX_LUX_THRESHOLD, lux_agg + self._lux_margin(lux_agg))
        if target <= self.lux_threshold:
            return False

        updated = self.lux_threshold + self.learning_rate * (
            target - self.lux_threshold
        )
        self.lux_threshold = round(
            min(MAX_LUX_THRESHOLD, max(MIN_LUX_THRESHOLD, updated)), 1
        )
        await self.async_save()
        return True

    async def async_record_too_bright(self, pre_on_lux: float) -> bool:
        """Apply downward EMA step when human turns light off within 180s of auto-on."""
        target = max(
            MIN_LUX_THRESHOLD, pre_on_lux - self._lux_margin(pre_on_lux)
        )
        if target >= self.lux_threshold:
            _LOGGER.debug(
                "[%s] Ignoring downward lux update: pre_on_lux=%.1f -> target=%.1f >= L_th=%.1f",
                self.entry_id,
                pre_on_lux,
                target,
                self.lux_threshold,
            )
            return False

        updated = self.lux_threshold + self.learning_rate * (
            target - self.lux_threshold
        )
        self.lux_threshold = round(
            min(MAX_LUX_THRESHOLD, max(MIN_LUX_THRESHOLD, updated)), 1
        )
        await self.async_save()
        return True

    async def async_reset(
        self,
        reset_curves: bool = True,
        reset_lux_threshold: bool = True,
    ) -> None:
        """Reset learned override curves and/or gatekeeper lux threshold."""
        if reset_curves:
            self.brightness_overrides = []
            self.kelvin_overrides = []
        if reset_lux_threshold:
            self.lux_threshold = DEFAULT_LUX_THRESHOLD
        await self.async_save()