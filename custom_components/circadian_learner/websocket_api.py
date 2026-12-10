"""Websocket commands feeding the circadian curve dashboard card."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN, signal_learner_updated
from .curve import async_build_curve_payload

if TYPE_CHECKING:
    from . import CircadianZoneRuntime

_LOGGER = logging.getLogger(__name__)

WS_ZONES = f"{DOMAIN}/zones"
WS_CURVE = f"{DOMAIN}/curve"
WS_SUBSCRIBE_CURVE = f"{DOMAIN}/subscribe_curve"

TARGET_SCHEMA = {
    vol.Optional("entry_id"): str,
    vol.Optional("entity_id"): str,
}


class ZoneNotFound(Exception):
    """Raised when a websocket target does not resolve to a loaded zone."""


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register all websocket commands for the integration."""
    websocket_api.async_register_command(hass, ws_zones)
    websocket_api.async_register_command(hass, ws_curve)
    websocket_api.async_register_command(hass, ws_subscribe_curve)


@callback
def _get_runtime(hass: HomeAssistant, entry_id: str) -> CircadianZoneRuntime | None:
    """Return runtime data for a loaded zone entry, or None."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        return None
    if entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data


@callback
def _resolve_entry_id(hass: HomeAssistant, msg: dict[str, Any]) -> str:
    """Resolve entry_id / entity_id (or the only zone) to a config entry id."""
    if entry_id := msg.get("entry_id"):
        if _get_runtime(hass, entry_id) is None:
            raise ZoneNotFound(f"No loaded Circadian Learner zone '{entry_id}'")
        return entry_id

    if entity_id := msg.get("entity_id"):
        reg_entry = er.async_get(hass).async_get(entity_id)
        if (
            reg_entry is None
            or reg_entry.platform != DOMAIN
            or reg_entry.config_entry_id is None
        ):
            raise ZoneNotFound(f"'{entity_id}' is not a Circadian Learner entity")
        if _get_runtime(hass, reg_entry.config_entry_id) is None:
            raise ZoneNotFound(f"Zone of '{entity_id}' is not loaded")
        return reg_entry.config_entry_id

    loaded = hass.config_entries.async_loaded_entries(DOMAIN)
    if len(loaded) == 1:
        return loaded[0].entry_id
    raise ZoneNotFound("Specify entry_id or entity_id (multiple or no zones loaded)")


@websocket_api.websocket_command({vol.Required("type"): WS_ZONES})
@callback
def ws_zones(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List loaded zones (used by the card to pick a default)."""
    connection.send_result(
        msg["id"],
        [
            {"entry_id": entry.entry_id, "zone_name": entry.runtime_data.coordinator.zone_name}
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        ],
    )


@websocket_api.websocket_command({vol.Required("type"): WS_CURVE, **TARGET_SCHEMA})
@websocket_api.async_response
async def ws_curve(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return a one-shot curve payload for a zone."""
    try:
        entry_id = _resolve_entry_id(hass, msg)
    except ZoneNotFound as err:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
        return
    runtime = _get_runtime(hass, entry_id)
    assert runtime is not None
    connection.send_result(msg["id"], await async_build_curve_payload(hass, runtime))


@websocket_api.websocket_command(
    {vol.Required("type"): WS_SUBSCRIBE_CURVE, **TARGET_SCHEMA}
)
@callback
def ws_subscribe_curve(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Push the curve payload now and again whenever the zone's learner changes."""
    try:
        entry_id = _resolve_entry_id(hass, msg)
    except ZoneNotFound as err:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
        return

    msg_id: int = msg["id"]
    # Coalesce bursts (e.g. brightness + Kelvin committed together) into one build.
    running = False
    dirty = False

    async def _push() -> None:
        nonlocal running, dirty
        try:
            while True:
                dirty = False
                runtime = _get_runtime(hass, entry_id)
                if runtime is None:
                    # Mid-reload; the reloaded entry fires the signal again.
                    return
                payload = await async_build_curve_payload(hass, runtime)
                if msg_id not in connection.subscriptions:
                    return
                connection.send_message(websocket_api.event_message(msg_id, payload))
                if not dirty:
                    return
        except Exception:
            _LOGGER.exception("Failed to build curve payload for %s", entry_id)
        finally:
            running = False

    @callback
    def _schedule_push() -> None:
        nonlocal running, dirty
        dirty = True
        if not running:
            running = True
            hass.async_create_background_task(
                _push(), f"{DOMAIN} curve push {entry_id}"
            )

    connection.subscriptions[msg_id] = async_dispatcher_connect(
        hass, signal_learner_updated(entry_id), _schedule_push
    )
    connection.send_result(msg_id)
    _schedule_push()
