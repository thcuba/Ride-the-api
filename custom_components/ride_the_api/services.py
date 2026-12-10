"""Services for the Ride-the-API integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from .const import (
    ATTR_COMMAND,
    ATTR_DEVICE_ID,
    ATTR_PARAMS,
    DOMAIN,
    SERVICE_SEND_COMMAND,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): str,
        vol.Required(ATTR_COMMAND): str,
        vol.Optional(ATTR_PARAMS, default={}): dict,
    }
)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's services once."""
    if hass.services.has_service(DOMAIN, SERVICE_SEND_COMMAND):
        return

    async def _handle_send_command(call: ServiceCall) -> None:
        device_id = call.data[ATTR_DEVICE_ID]
        command = call.data[ATTR_COMMAND]
        params: dict[str, Any] = call.data.get(ATTR_PARAMS) or {}

        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is not ConfigEntryState.LOADED:
                continue
            coordinator = hass.data[DOMAIN][entry.entry_id]
            if device_id not in coordinator.data:
                continue
            try:
                await coordinator.async_send_command(device_id, command, params)
            except Exception as err:  # noqa: BLE001 - surface to the user
                raise HomeAssistantError(
                    f"Command '{command}' failed for {device_id}: {err}"
                ) from err
            await coordinator.async_request_refresh()
            return

        raise HomeAssistantError(f"Device '{device_id}' not found on any Ride-the-API hub")

    hass.services.async_register(
        DOMAIN, SERVICE_SEND_COMMAND, _handle_send_command, schema=SERVICE_SCHEMA
    )
