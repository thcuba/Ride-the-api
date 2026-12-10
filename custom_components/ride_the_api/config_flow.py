"""Configurazione da interfaccia: URL e chiave, niente YAML."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import RideApiClient, RideApiError
from .const import CONF_API_KEY, CONF_BASE_URL, DEFAULT_NAME, DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER = vol.Schema(
    {
        vol.Required(CONF_BASE_URL, default="http://homeassistant.local:8911"): str,
        vol.Required(CONF_API_KEY): str,
    }
)


class RideApiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Una hub per installazione: la chiave viene verificata prima di salvare."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        errors: dict[str, str] = {}
        if user_input is not None:
            base_url = user_input[CONF_BASE_URL].rstrip("/")
            client = RideApiClient(
                async_get_clientsession(self.hass), base_url, user_input[CONF_API_KEY]
            )
            try:
                await client.async_get_devices()
            except RideApiError as exc:
                # il messaggio dice cosa e' andato storto senza ripetere la chiave
                _LOGGER.warning("Configurazione rifiutata: %s", exc)
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(base_url)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=DEFAULT_NAME, data={**user_input, CONF_BASE_URL: base_url}
                )

        return self.async_show_form(step_id="user", data_schema=STEP_USER, errors=errors)
