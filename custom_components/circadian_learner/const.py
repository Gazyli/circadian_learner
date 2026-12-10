"""Constants for the Circadian Learner integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "circadian_learner"

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.NUMBER,
]

# Tier 1 Configuration Keys
CONF_ZONE_NAME = "zone_name"
CONF_LIGHTS = "lights"
CONF_SENSORS = "sensors"
CONF_AGGREGATION = "aggregation"
CONF_MIN_KELVIN = "min_kelvin"
CONF_MAX_KELVIN = "max_kelvin"
CONF_MIN_BRIGHTNESS = "min_brightness"
CONF_MAX_BRIGHTNESS = "max_brightness"

# Tier 2 Configuration Keys (OptionsFlow)
CONF_MANUAL_TRIGGERS = "manual_triggers"
CONF_PHI_1 = "phi_1"
CONF_PHI_2 = "phi_2"
CONF_PHI_3 = "phi_3"
CONF_PHI_4 = "phi_4"
CONF_SPREAD_MINUTES = "spread_minutes"
CONF_LEARNING_SPEED = "learning_speed"
CONF_DAMPING_C = "damping_c"
CONF_SLEEP_BRIGHTNESS = "sleep_brightness"
CONF_SLEEP_KELVIN = "sleep_kelvin"
CONF_OVERRIDE_TIMEOUT_MIN = "override_timeout_min"
CONF_LATCH_ENTITIES = "latch_entities"

# Tier 1 Defaults
DEFAULT_AGGREGATION = "min"
AGGREGATION_MIN = "min"
AGGREGATION_GEOMEAN = "geomean"
AGGREGATION_MEAN = "mean"
AGGREGATION_MEDIAN = "median"
AGGREGATION_OPTIONS: list[str] = [
    AGGREGATION_MIN,
    AGGREGATION_GEOMEAN,
    AGGREGATION_MEAN,
    AGGREGATION_MEDIAN,
]

DEFAULT_MIN_KELVIN = 2700
DEFAULT_MAX_KELVIN = 5500
DEFAULT_MIN_BRIGHTNESS = 15
DEFAULT_MAX_BRIGHTNESS = 100

# Tier 2 Defaults
DEFAULT_MANUAL_TRIGGERS: list[str] = []
DEFAULT_LATCH_ENTITIES: list[str] = []
DEFAULT_PHI_1 = 0.00
DEFAULT_PHI_2 = 0.12
DEFAULT_PHI_3 = 0.45
DEFAULT_PHI_4 = 0.62
DEFAULT_SPREAD_MINUTES = 45

DEFAULT_LEARNING_SPEED = "balanced"
LEARNING_SPEED_SLOW = "slow"
LEARNING_SPEED_BALANCED = "balanced"
LEARNING_SPEED_FAST = "fast"
LEARNING_SPEED_OPTIONS: list[str] = [
    LEARNING_SPEED_SLOW,
    LEARNING_SPEED_BALANCED,
    LEARNING_SPEED_FAST,
]
LEARNING_SPEED_MAP: dict[str, float] = {
    LEARNING_SPEED_SLOW: 0.15,
    LEARNING_SPEED_BALANCED: 0.25,
    LEARNING_SPEED_FAST: 0.40,
}

DEFAULT_DAMPING_C = 0.25
DEFAULT_SLEEP_BRIGHTNESS = 10
DEFAULT_SLEEP_KELVIN = 2700
DEFAULT_OVERRIDE_TIMEOUT_MIN = 240

# Tier 3 Internal Constants
UPDATE_INTERVAL_SEC = 60
INITIAL_TURN_ON_TRANSITION = 0.5
PERIODIC_DRIFT_TRANSITION = 10.0
RESYNC_TRANSITION = 1.5
MATTER_SETTLING_BUFFER = 2.0
MANUAL_TRIGGER_TTL_SEC = 2.0
DEBOUNCE_SEC = 15.0
DWELL_TIME_SEC = 120.0
AUTO_OFF_LEARNING_WINDOW_SEC = 180.0
UNLATCH_COOLDOWN_SEC = 10.0
MIN_UNLATCH_SETTLE_SEC = 5.0
SENSOR_POST_OFF_MARGIN_SEC = 2.0
DARK_CONFIRM_SEC = 5.0

BRIGHTNESS_DEADBAND_PCT = 0.8
KELVIN_DEADBAND = 25

DROPOUT_WEIGHT_MIN = 0.20
MAX_STORED_POINTS = 500
EPSILON = 1e-9

MIN_LUX_THRESHOLD = 0.2
MAX_LUX_THRESHOLD = 500.0
DEFAULT_LUX_THRESHOLD = 3.0
PLAUSIBILITY_GATE_MULTIPLIER = 2.0

# Persistence
STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = "circadian_learner"
DEFAULT_PROFILE = "default"

# Services
SERVICE_RESET_LEARNING = "reset_learning"
SERVICE_RESYNC_ZONE = "resync_zone"

ATTR_ENTRY_ID = "entry_id"
ATTR_RESET_CURVES = "reset_curves"
ATTR_RESET_LUX_THRESHOLD = "reset_lux_threshold"

# Frontend (dashboard card)
FRONTEND_URL_BASE = f"/{DOMAIN}/frontend"
CARD_FILENAME = "circadian-curve-card.js"
CURVE_SAMPLES = 288  # one sample per 5 minutes of a day / per 1/288 of phase


def signal_learner_updated(entry_id: str) -> str:
    """Dispatcher signal fired when a zone's learned state or config changes."""
    return f"{DOMAIN}_learner_updated_{entry_id}"