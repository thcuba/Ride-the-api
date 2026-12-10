"""Polling of the catalog, in one place."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import RideApiClient, RideApiConnectionError, RideApiError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class RideDevice:
    """One device, as the catalog describes it. Nothing brand-specific."""

    device_id: str
    name: str
    protocol: str
    capabilities: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    available: bool = True

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> RideDevice:
        capabilities = payload.get("capabilities")
        state = payload.get("state")
        return cls(
            device_id=str(payload.get("device_id", "")),
            name=str(payload.get("name") or payload.get("device_id") or "Device"),
            protocol=str(payload.get("protocol", "")),
            capabilities=(
                [str(item) for item in capabilities] if isinstance(capabilities, list) else []
            ),
            state=state if isinstance(state, dict) else {},
            available=bool(payload.get("available", True)),
        )


class RideApiCoordinator(DataUpdateCoordinator[dict[str, RideDevice]]):
    def __init__(self, hass: HomeAssistant, client: RideApiClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client

    async def _async_update_data(self) -> dict[str, RideDevice]:
        try:
            payload = await self.client.async_get_devices()
        except RideApiConnectionError as exc:
            raise UpdateFailed(str(exc)) from exc
        except RideApiError as exc:
            # una chiave rifiutata non e' un errore temporaneo: l'utente deve reinserirla
            if "401" in str(exc) or "403" in str(exc):
                raise ConfigEntryAuthFailed(str(exc)) from exc
            raise UpdateFailed(str(exc)) from exc

        devices = payload.get("devices") if isinstance(payload, dict) else None
        if devices is None and isinstance(payload, list):
            devices = payload
        if not isinstance(devices, list):
            raise UpdateFailed("the catalog answered without a devices list")

        parsed = {
            device.device_id: device
            for device in (RideDevice.from_api(item) for item in devices if isinstance(item, dict))
            if device.device_id
        }
        _LOGGER.debug("Catalogo: %d dispositivi", len(parsed))
        return parsed
