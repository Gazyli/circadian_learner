"""Integration setup, unload, storage initialization, and service registration."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_ENTRY_ID,
    ATTR_RESET_CURVES,
    ATTR_RESET_LUX_THRESHOLD,
    CARD_FILENAME,
    CONF_DAMPING_C,
    CONF_LEARNING_SPEED,
    CONF_SPREAD_MINUTES,
    CONF_ZONE_NAME,
    DEFAULT_DAMPING_C,
    DEFAULT_LEARNING_SPEED,
    DEFAULT_SPREAD_MINUTES,
    DOMAIN,
    FRONTEND_URL_BASE,
    INITIAL_TURN_ON_TRANSITION,
    LEARNING_SPEED_MAP,
    PLATFORMS,
    SERVICE_RESET_LEARNING,
    SERVICE_RESYNC_ZONE,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .controller import CircadianZoneController
from .coordinator import CircadianZoneCoordinator
from .learner import CircadianLearnerModel
from .websocket_api import async_register_websocket_commands

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass(slots=True)
class CircadianZoneRuntime:
    """Runtime container stored on entry.runtime_data."""

    entry: ConfigEntry
    learner: CircadianLearnerModel
    coordinator: CircadianZoneCoordinator
    controller: CircadianZoneController
    device_info: DeviceInfo


type CircadianConfigEntry = ConfigEntry[CircadianZoneRuntime]

SERVICE_RESYNC_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
        vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    }
)

SERVICE_RESET_LEARNING_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
        vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_RESET_CURVES, default=True): cv.boolean,
        vol.Optional(ATTR_RESET_LUX_THRESHOLD, default=True): cv.boolean,
    }
)


def _resolve_target_runtimes(
    hass: HomeAssistant, call: ServiceCall
) -> list[CircadianZoneRuntime]:
    """Resolve target CircadianZoneRuntime instances from entry_id, entity_id, or device_id."""
    entries: list[CircadianConfigEntry] = hass.config_entries.async_loaded_entries(
        DOMAIN
    )
    domain_data = {entry.entry_id: entry.runtime_data for entry in entries}
    if not domain_data:
        raise ServiceValidationError("No Circadian Learner zones are loaded.")

    matched_entry_ids: set[str] = set()

    explicit_entry_id: str | None = call.data.get(ATTR_ENTRY_ID)
    if explicit_entry_id:
        if explicit_entry_id not in domain_data:
            raise ServiceValidationError(
                f"Unknown Circadian Learner entry_id: {explicit_entry_id}"
            )
        matched_entry_ids.add(explicit_entry_id)

    entity_ids: list[str] = call.data.get(ATTR_ENTITY_ID) or []
    if entity_ids:
        ent_reg = er.async_get(hass)
        for entity_id in entity_ids:
            reg_entry = ent_reg.async_get(entity_id)
            if (
                reg_entry is not None
                and reg_entry.config_entry_id in domain_data
            ):
                matched_entry_ids.add(reg_entry.config_entry_id)
                continue
            for eid, runtime in domain_data.items():
                if (
                    entity_id in runtime.coordinator.lights
                    or entity_id in runtime.coordinator.sensors
                ):
                    matched_entry_ids.add(eid)

    device_ids: list[str] = call.data.get(ATTR_DEVICE_ID) or []
    if device_ids:
        dev_reg = dr.async_get(hass)
        for device_id in device_ids:
            device = dev_reg.async_get(device_id)
            if device is not None:
                for cfg_eid in device.config_entries:
                    if cfg_eid in domain_data:
                        matched_entry_ids.add(cfg_eid)

    if not matched_entry_ids:
        if (
            not explicit_entry_id
            and not entity_ids
            and not device_ids
            and len(domain_data) == 1
        ):
            return list(domain_data.values())
        raise ServiceValidationError(
            "Target a valid circadian_learner entry_id, entity_id, or device_id."
        )

    return [domain_data[eid] for eid in matched_entry_ids]


def _register_services(hass: HomeAssistant) -> None:
    """Register domain-level services once at integration setup."""
    if not hass.services.has_service(DOMAIN, SERVICE_RESYNC_ZONE):

        async def _handle_resync_zone(call: ServiceCall) -> None:
            for runtime in _resolve_target_runtimes(hass, call):
                await runtime.controller.async_resync_zone()

        hass.services.async_register(
            DOMAIN,
            SERVICE_RESYNC_ZONE,
            _handle_resync_zone,
            schema=SERVICE_RESYNC_SCHEMA,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_RESET_LEARNING):

        async def _handle_reset_learning(call: ServiceCall) -> None:
            reset_curves: bool = call.data[ATTR_RESET_CURVES]
            reset_lux: bool = call.data[ATTR_RESET_LUX_THRESHOLD]
            if not reset_curves and not reset_lux:
                return

            for runtime in _resolve_target_runtimes(hass, call):
                await runtime.learner.async_reset(
                    reset_curves=reset_curves,
                    reset_lux_threshold=reset_lux,
                )
                if reset_lux:
                    runtime.coordinator.notify_lux_threshold_changed()
                await runtime.coordinator.async_refresh()
                if (
                    reset_curves
                    and runtime.coordinator.adaptive_lighting
                    and runtime.coordinator.data is not None
                ):
                    active_lights = runtime.controller.get_active_lights()
                    if active_lights:
                        await runtime.controller.async_apply_targets(
                            active_lights,
                            transition=INITIAL_TURN_ON_TRANSITION,
                            respect_overrides=True,
                            state_override=runtime.coordinator.data,
                        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_RESET_LEARNING,
            _handle_reset_learning,
            schema=SERVICE_RESET_LEARNING_SCHEMA,
        )


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the bundled dashboard card and load it on every frontend page."""
    card_path = Path(__file__).parent / "frontend" / CARD_FILENAME
    url = f"{FRONTEND_URL_BASE}/{CARD_FILENAME}"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(url, str(card_path), cache_headers=True)]
    )
    # Cache-bust on every change to the file (cache_headers makes browsers keep it).
    mtime = await hass.async_add_executor_job(lambda: int(card_path.stat().st_mtime))
    add_extra_js_url(hass, f"{url}?v={mtime}")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Circadian Learner component, services, card and websocket API."""
    _register_services(hass)
    async_register_websocket_commands(hass)
    await _async_register_frontend(hass)
    return True


async def _async_update_options(
    hass: HomeAssistant, entry: CircadianConfigEntry
) -> None:
    """Reload config entry when Tier 2 options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(
    hass: HomeAssistant, entry: CircadianConfigEntry
) -> bool:
    """Set up a Circadian Learner zone from a config entry."""
    cfg: dict[str, Any] = {**entry.data, **entry.options}

    zone_name = str(cfg.get(CONF_ZONE_NAME, entry.title)).strip()
    spread_minutes = float(cfg.get(CONF_SPREAD_MINUTES, DEFAULT_SPREAD_MINUTES))
    speed_key = str(cfg.get(CONF_LEARNING_SPEED, DEFAULT_LEARNING_SPEED))
    learning_rate = LEARNING_SPEED_MAP.get(
        speed_key, LEARNING_SPEED_MAP[DEFAULT_LEARNING_SPEED]
    )
    damping_c = float(cfg.get(CONF_DAMPING_C, DEFAULT_DAMPING_C))

    learner = CircadianLearnerModel(
        hass=hass,
        entry_id=entry.entry_id,
        spread_minutes=spread_minutes,
        learning_rate=learning_rate,
        damping_c=damping_c,
    )
    await learner.async_load()

    coordinator = CircadianZoneCoordinator(
        hass=hass,
        entry=entry,
        learner=learner,
    )
    controller = CircadianZoneController(
        hass=hass,
        entry=entry,
        coordinator=coordinator,
        learner=learner,
    )
    coordinator.controller = controller

    entry.runtime_data = CircadianZoneRuntime(
        entry=entry,
        learner=learner,
        coordinator=coordinator,
        controller=controller,
        device_info=DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=zone_name,
            manufacturer="Circadian Learner",
            model="Adaptive Circadian Zone",
        ),
    )

    coordinator.async_setup_listeners()
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Start light/trigger listeners after switch entities restore saved states.
    controller.async_setup()

    entry.async_on_unload(entry.add_update_listener(_async_update_options))

    # Reloads (e.g. options changed) alter the base curve; refresh open cards.
    learner.async_notify_changed()

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: CircadianConfigEntry
) -> bool:
    """Unload a Circadian Learner zone config entry cleanly."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry.runtime_data.controller.async_shutdown()
        entry.runtime_data.coordinator.async_shutdown_listeners()
    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant, entry: CircadianConfigEntry
) -> None:
    """Delete persisted .storage data when a config entry is permanently removed."""
    store: Store[dict[str, Any]] = Store(
        hass,
        version=STORAGE_VERSION,
        key=f"{STORAGE_KEY_PREFIX}.{entry.entry_id}",
    )
    await store.async_remove()