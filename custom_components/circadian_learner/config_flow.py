from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    AGGREGATION_OPTIONS,
    CONF_AGGREGATION,
    CONF_DAMPING_C,
    CONF_LATCH_ENTITIES,
    CONF_LEARNING_SPEED,
    CONF_LIGHTS,
    CONF_MANUAL_TRIGGERS,
    CONF_MAX_BRIGHTNESS,
    CONF_MAX_KELVIN,
    CONF_MIN_BRIGHTNESS,
    CONF_MIN_KELVIN,
    CONF_OVERRIDE_TIMEOUT_MIN,
    CONF_PHI_1,
    CONF_PHI_2,
    CONF_PHI_3,
    CONF_PHI_4,
    CONF_SENSORS,
    CONF_SLEEP_BRIGHTNESS,
    CONF_SLEEP_KELVIN,
    CONF_SPREAD_MINUTES,
    CONF_ZONE_NAME,
    DEFAULT_AGGREGATION,
    DEFAULT_DAMPING_C,
    DEFAULT_LATCH_ENTITIES,
    DEFAULT_LEARNING_SPEED,
    DEFAULT_MANUAL_TRIGGERS,
    DEFAULT_MAX_BRIGHTNESS,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_BRIGHTNESS,
    DEFAULT_MIN_KELVIN,
    DEFAULT_OVERRIDE_TIMEOUT_MIN,
    DEFAULT_PHI_1,
    DEFAULT_PHI_2,
    DEFAULT_PHI_3,
    DEFAULT_PHI_4,
    DEFAULT_SLEEP_BRIGHTNESS,
    DEFAULT_SLEEP_KELVIN,
    DEFAULT_SPREAD_MINUTES,
    DOMAIN,
    LEARNING_SPEED_OPTIONS,
)


def _as_int(value: Any, default: int) -> int:
    """Safely round a numeric selector value to an integer."""
    return round(float(value)) if value is not None else default


def _validate_tier1_fields(
    user_input: dict[str, Any], errors: dict[str, str]
) -> None:
    """Validate Tier 1 light, sensor, Kelvin, and brightness fields."""
    if not user_input.get(CONF_LIGHTS):
        errors[CONF_LIGHTS] = "no_lights"
    if not user_input.get(CONF_SENSORS):
        errors[CONF_SENSORS] = "no_sensors"

    min_k = _as_int(user_input.get(CONF_MIN_KELVIN), DEFAULT_MIN_KELVIN)
    max_k = _as_int(user_input.get(CONF_MAX_KELVIN), DEFAULT_MAX_KELVIN)
    if max_k < min_k:
        errors[CONF_MAX_KELVIN] = "invalid_kelvin_range"

    min_b = _as_int(user_input.get(CONF_MIN_BRIGHTNESS), DEFAULT_MIN_BRIGHTNESS)
    max_b = _as_int(user_input.get(CONF_MAX_BRIGHTNESS), DEFAULT_MAX_BRIGHTNESS)
    if max_b < min_b:
        errors[CONF_MAX_BRIGHTNESS] = "invalid_brightness_range"


def _build_zone_schema(*, include_tier2: bool) -> vol.Schema:
    """Build static Voluptuous schema for Tier 1 setup and Tier 2 options."""
    fields: dict[Any, Any] = {}
    if not include_tier2:
        fields[vol.Required(CONF_ZONE_NAME)] = TextSelector()

    fields.update(
        {
            vol.Required(CONF_LIGHTS): EntitySelector(
                EntitySelectorConfig(domain="light", multiple=True)
            ),
            vol.Required(CONF_SENSORS): EntitySelector(
                EntitySelectorConfig(
                    domain="sensor",
                    device_class="illuminance",
                    multiple=True,
                )
            ),
            vol.Optional(
                CONF_AGGREGATION, default=DEFAULT_AGGREGATION
            ): SelectSelector(
                SelectSelectorConfig(
                    options=AGGREGATION_OPTIONS,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_MIN_KELVIN, default=DEFAULT_MIN_KELVIN
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1800,
                    max=6500,
                    step=100,
                    unit_of_measurement="K",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_MAX_KELVIN, default=DEFAULT_MAX_KELVIN
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1800,
                    max=6500,
                    step=100,
                    unit_of_measurement="K",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_MIN_BRIGHTNESS, default=DEFAULT_MIN_BRIGHTNESS
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            vol.Optional(
                CONF_MAX_BRIGHTNESS, default=DEFAULT_MAX_BRIGHTNESS
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
        }
    )

    if include_tier2:
        fields.update(
            {
                vol.Optional(
                    CONF_MANUAL_TRIGGERS, default=list(DEFAULT_MANUAL_TRIGGERS)
                ): EntitySelector(EntitySelectorConfig(multiple=True)),
                vol.Optional(
                    CONF_LATCH_ENTITIES, default=list(DEFAULT_LATCH_ENTITIES)
                ): EntitySelector(
                    EntitySelectorConfig(domain=["light", "switch"], multiple=True)
                ),
                vol.Optional(CONF_PHI_1, default=DEFAULT_PHI_1): NumberSelector(
                    NumberSelectorConfig(
                        min=0.00,
                        max=0.95,
                        step=0.01,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_PHI_2, default=DEFAULT_PHI_2): NumberSelector(
                    NumberSelectorConfig(
                        min=0.01,
                        max=0.96,
                        step=0.01,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_PHI_3, default=DEFAULT_PHI_3): NumberSelector(
                    NumberSelectorConfig(
                        min=0.02,
                        max=0.98,
                        step=0.01,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_PHI_4, default=DEFAULT_PHI_4): NumberSelector(
                    NumberSelectorConfig(
                        min=0.05,
                        max=0.99,
                        step=0.01,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_SPREAD_MINUTES, default=DEFAULT_SPREAD_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=15,
                        max=180,
                        step=5,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_LEARNING_SPEED, default=DEFAULT_LEARNING_SPEED
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=LEARNING_SPEED_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_DAMPING_C, default=DEFAULT_DAMPING_C
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.10,
                        max=1.00,
                        step=0.05,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_SLEEP_BRIGHTNESS, default=DEFAULT_SLEEP_BRIGHTNESS
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=30,
                        step=1,
                        unit_of_measurement="%",
                        mode=NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    CONF_SLEEP_KELVIN, default=DEFAULT_SLEEP_KELVIN
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1800,
                        max=3000,
                        step=100,
                        unit_of_measurement="K",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_OVERRIDE_TIMEOUT_MIN,
                    default=DEFAULT_OVERRIDE_TIMEOUT_MIN,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=720,
                        step=15,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )

    return vol.Schema(fields)


class CircadianLearnerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle initial setup config flow for a Circadian Learner zone."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle Tier 1 initial zone setup step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            zone_name = str(user_input.get(CONF_ZONE_NAME, "")).strip()
            if not zone_name:
                errors[CONF_ZONE_NAME] = "empty_zone_name"

            _validate_tier1_fields(user_input, errors)

            if not errors:
                await self.async_set_unique_id(zone_name.lower())
                self._abort_if_unique_id_configured()

                cleaned_data: dict[str, Any] = {
                    CONF_ZONE_NAME: zone_name,
                    CONF_LIGHTS: list(dict.fromkeys(user_input[CONF_LIGHTS])),
                    CONF_SENSORS: list(dict.fromkeys(user_input[CONF_SENSORS])),
                    CONF_AGGREGATION: str(
                        user_input.get(CONF_AGGREGATION, DEFAULT_AGGREGATION)
                    ),
                    CONF_MIN_KELVIN: _as_int(
                        user_input.get(CONF_MIN_KELVIN), DEFAULT_MIN_KELVIN
                    ),
                    CONF_MAX_KELVIN: _as_int(
                        user_input.get(CONF_MAX_KELVIN), DEFAULT_MAX_KELVIN
                    ),
                    CONF_MIN_BRIGHTNESS: _as_int(
                        user_input.get(CONF_MIN_BRIGHTNESS),
                        DEFAULT_MIN_BRIGHTNESS,
                    ),
                    CONF_MAX_BRIGHTNESS: _as_int(
                        user_input.get(CONF_MAX_BRIGHTNESS),
                        DEFAULT_MAX_BRIGHTNESS,
                    ),
                }
                return self.async_create_entry(title=zone_name, data=cleaned_data)

        schema = self.add_suggested_values_to_schema(
            _build_zone_schema(include_tier2=False), user_input
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> CircadianLearnerOptionsFlow:
        """Return the OptionsFlow handler for Tier 2 zone tuning."""
        return CircadianLearnerOptionsFlow()


class CircadianLearnerOptionsFlow(OptionsFlow):
    """Handle Tier 2 zone tuning options flow."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage zone tuning and hardware parameters."""
        errors: dict[str, str] = {}
        current = {**self.config_entry.data, **self.config_entry.options}

        if user_input is not None:
            _validate_tier1_fields(user_input, errors)

            phi_1 = float(user_input.get(CONF_PHI_1, DEFAULT_PHI_1))
            phi_2 = float(user_input.get(CONF_PHI_2, DEFAULT_PHI_2))
            phi_3 = float(user_input.get(CONF_PHI_3, DEFAULT_PHI_3))
            phi_4 = float(user_input.get(CONF_PHI_4, DEFAULT_PHI_4))

            if not (0.0 <= phi_1 < phi_2 < phi_3 < phi_4 < 1.0):
                errors[CONF_PHI_1] = "invalid_phi_order"

            if not errors:
                cleaned_options: dict[str, Any] = {
                    CONF_LIGHTS: list(dict.fromkeys(user_input[CONF_LIGHTS])),
                    CONF_SENSORS: list(dict.fromkeys(user_input[CONF_SENSORS])),
                    CONF_AGGREGATION: str(
                        user_input.get(CONF_AGGREGATION, DEFAULT_AGGREGATION)
                    ),
                    CONF_MIN_KELVIN: _as_int(
                        user_input.get(CONF_MIN_KELVIN), DEFAULT_MIN_KELVIN
                    ),
                    CONF_MAX_KELVIN: _as_int(
                        user_input.get(CONF_MAX_KELVIN), DEFAULT_MAX_KELVIN
                    ),
                    CONF_MIN_BRIGHTNESS: _as_int(
                        user_input.get(CONF_MIN_BRIGHTNESS),
                        DEFAULT_MIN_BRIGHTNESS,
                    ),
                    CONF_MAX_BRIGHTNESS: _as_int(
                        user_input.get(CONF_MAX_BRIGHTNESS),
                        DEFAULT_MAX_BRIGHTNESS,
                    ),
                    CONF_MANUAL_TRIGGERS: list(
                        dict.fromkeys(
                            user_input.get(
                                CONF_MANUAL_TRIGGERS, DEFAULT_MANUAL_TRIGGERS
                            )
                        )
                    ),
                    CONF_LATCH_ENTITIES: [
                        eid
                        for eid in dict.fromkeys(
                            user_input.get(
                                CONF_LATCH_ENTITIES, DEFAULT_LATCH_ENTITIES
                            )
                        )
                        if eid not in user_input[CONF_LIGHTS]
                    ],
                    CONF_PHI_1: round(phi_1, 4),
                    CONF_PHI_2: round(phi_2, 4),
                    CONF_PHI_3: round(phi_3, 4),
                    CONF_PHI_4: round(phi_4, 4),
                    CONF_SPREAD_MINUTES: _as_int(
                        user_input.get(CONF_SPREAD_MINUTES),
                        DEFAULT_SPREAD_MINUTES,
                    ),
                    CONF_LEARNING_SPEED: str(
                        user_input.get(
                            CONF_LEARNING_SPEED, DEFAULT_LEARNING_SPEED
                        )
                    ),
                    CONF_DAMPING_C: round(
                        float(user_input.get(CONF_DAMPING_C, DEFAULT_DAMPING_C)),
                        4,
                    ),
                    CONF_SLEEP_BRIGHTNESS: _as_int(
                        user_input.get(CONF_SLEEP_BRIGHTNESS),
                        DEFAULT_SLEEP_BRIGHTNESS,
                    ),
                    CONF_SLEEP_KELVIN: _as_int(
                        user_input.get(CONF_SLEEP_KELVIN), DEFAULT_SLEEP_KELVIN
                    ),
                    CONF_OVERRIDE_TIMEOUT_MIN: _as_int(
                        user_input.get(CONF_OVERRIDE_TIMEOUT_MIN),
                        DEFAULT_OVERRIDE_TIMEOUT_MIN,
                    ),
                }
                return self.async_create_entry(title="", data=cleaned_options)

        suggested = user_input if user_input is not None else current
        schema = self.add_suggested_values_to_schema(
            _build_zone_schema(include_tier2=True), suggested
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )