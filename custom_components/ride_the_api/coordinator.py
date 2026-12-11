"""Polling of the catalog, in one place.

The hub already decides *what* a device is: ``/api/ha/devices`` returns, for every device, the
entity descriptors its capabilities imply. This coordinator only carries that answer around, so
the platforms below never have to know a brand, a protocol or a device class.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import RideApiClient, RideApiConnectionError, RideApiError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class RideTheApiDevice:
    """One device, as the catalog describes it. Nothing brand-specific."""

    device_id: str
    name: str
    protocol: str
    capabilities: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    entities: list[dict[str, Any]] = field(default_factory=list)
    available: bool = True

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> RideTheApiDevice:
        capabilities = payload.get("capabilities")
        state = payload.get("state")
        entities = payload.get("entities")
        return cls(
            device_id=str(payload.get("device_id", "")),
            name=str(payload.get("name") or payload.get("device_id") or "Device"),
            protocol=str(payload.get("protocol", "")),
            capabilities=(
                [str(item) for item in capabilities] if isinstance(capabilities, list) else []
            ),
            state=state if isinstance(state, dict) else {},
            entities=(
                [item for item in entities if isinstance(item, dict)]
                if isinstance(entities, list)
                else []
            ),
            available=bool(payload.get("available", True)),
        )

    def entities_for(self, platform: str) -> list[dict[str, Any]]:
        """The descriptors the hub says belong to one Home Assistant platform."""
        return [entity for entity in self.entities if entity.get("platform") == platform]

    def state_value(self, key: str) -> Any:
        """One reported value, or None when the device does not report it."""
        return self.state.get(key)


class RideTheApiCoordinator(DataUpdateCoordinator[dict[str, RideTheApiDevice]]):
    def __init__(self, hass: HomeAssistant, client: RideApiClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        # Gli eventi non sono stato: non stanno nel dizionario dei dispositivi, altrimenti ogni
        # polling sembrerebbe un cambio di dispositivo. Li tiene il coordinatore, e le entita'
        # ``event`` leggono da qui.
        self.events: list[dict[str, Any]] = []

    async def _async_update_data(self) -> dict[str, RideTheApiDevice]:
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
            for device in (
                RideTheApiDevice.from_api(item) for item in devices if isinstance(item, dict)
            )
            if device.device_id
        }
        await self._async_refresh_events()
        _LOGGER.debug("Catalogo: %d dispositivi", len(parsed))
        return parsed

    async def _async_refresh_events(self) -> None:
        """Un hub che non sa emettere eventi non deve rompere il polling dei dispositivi."""
        try:
            payload = await self.client.async_get_events()
        except RideApiError as exc:
            _LOGGER.debug("Eventi non disponibili: %s", exc)
            return
        events = payload.get("events") if isinstance(payload, dict) else None
        self.events = (
            [item for item in events if isinstance(item, dict)] if isinstance(events, list) else []
        )

    def events_for(self, device_id: str, kinds: tuple[str, ...]) -> list[dict[str, Any]]:
        """Gli eventi di un dispositivo, del tipo che l'entita' dichiara."""
        return [
            event
            for event in self.events
            if event.get("device_id") == device_id and str(event.get("kind") or "") in kinds
        ]

    async def async_send_command(
        self, device_id: str, command: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send one command, flattening a single-argument payload to the hub's ``value``.

        Il contratto del hub e' ``{"command": ..., "value": ...}``: un valore solo. Mandare un
        dizionario intero come ``value`` lo faceva arrivare all'handler come un argomento
        posizionale di tipo sbagliato, quindi qui si rifiuta invece di indovinare.
        """
        value: Any = None
        if params:
            if len(params) > 1:
                raise HomeAssistantError(
                    f"{command}: il hub accetta un valore solo, non {sorted(params)}"
                )
            value = next(iter(params.values()))
        return await self.client.async_send_command(device_id, command, value)
