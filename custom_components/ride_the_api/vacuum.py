"""Vacuum entities, driven by the catalog's capabilities."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.vacuum import StateVacuumEntity, VacuumEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CAP_CLEANING, CAP_FAN_SPEED, DOMAIN
from .coordinator import RideApiCoordinator, RideDevice
from .entity import RideEntity
from .mapping import activity_for, battery_level

_LOGGER = logging.getLogger(__name__)

FEATURES = (
    VacuumEntityFeature.START
    | VacuumEntityFeature.STOP
    | VacuumEntityFeature.PAUSE
    | VacuumEntityFeature.RETURN_HOME
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: RideApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    def _add_new() -> None:
        new = [
            RideVacuum(coordinator, device)
            for device_id, device in coordinator.data.items()
            if CAP_CLEANING in device.capabilities and device_id not in known
        ]
        if new:
            known.update(entity._device_id for entity in new)  # noqa: SLF001
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class RideVacuum(RideEntity, StateVacuumEntity):
    """Un dispositivo che il catalogo dichiara capace di pulire."""

    def __init__(self, coordinator: RideApiCoordinator, device: RideDevice) -> None:
        super().__init__(coordinator, device)
        features = FEATURES
        if CAP_FAN_SPEED in device.capabilities:
            features |= VacuumEntityFeature.FAN_SPEED
        self._attr_supported_features = features
        self._attr_name = None  # il nome del device basta

    @property
    def activity(self) -> Any:
        device = self._device
        if device is None:
            return None
        name = activity_for(device.state.get("state"))
        if name is None:
            return None
        return getattr(_VacuumActivity(), name, None)

    @property
    def battery_level(self) -> int | None:
        device = self._device
        return battery_level(device.state) if device is not None else None

    @property
    def fan_speed_list(self) -> list[str]:
        device = self._device
        if device is None or CAP_FAN_SPEED not in device.capabilities:
            return []
        speeds = device.state.get("fan_speed_list")
        if isinstance(speeds, list):
            return [str(speed) for speed in speeds]
        return ["low", "medium", "high"]

    @property
    def fan_speed(self) -> str | None:
        device = self._device
        if device is None:
            return None
        speed = device.state.get("fan_speed")
        return str(speed) if speed is not None else None

    async def _command(self, command: str, value: object | None = None) -> None:
        device = self._device
        if device is None:
            raise HomeAssistantError(f"{self.entity_id}: dispositivo non piu' nel catalogo")
        try:
            await self.coordinator.client.async_send_command(device.device_id, command, value)
        except Exception as exc:  # noqa: BLE001 - l'esito va detto all'utente, non inghiottito
            raise HomeAssistantError(f"{command} su {device.name}: {exc}") from exc
        await self.coordinator.async_request_refresh()

    async def async_start(self) -> None:
        await self._command("start")

    async def async_stop(self, **kwargs: Any) -> None:
        await self._command("stop")

    async def async_pause(self) -> None:
        await self._command("pause")

    async def async_return_to_base(self, **kwargs: Any) -> None:
        await self._command("return_to_base")

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        await self._command("set_fan_speed", fan_speed)


def _VacuumActivity() -> Any:
    """L'enum delle attivita', con un fallback per le versioni che non lo hanno."""
    try:
        from homeassistant.components.vacuum import VacuumActivity  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        return _LegacyActivity()
    return VacuumActivity


class _LegacyActivity:
    IDLE = "idle"
    CLEANING = "cleaning"
    PAUSED = "paused"
    RETURNING = "returning"
    DOCKED = "docked"
    ERROR = "error"
