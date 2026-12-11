"""Vacuum entities, driven by the catalog's capabilities.

Il hub dice gia' che questo dispositivo sa pulire; qui resta la traduzione dello stato
(``mapping.py``) e dei comandi, che sono le parole che gli handler del catalogo gia' usano.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.vacuum import StateVacuumEntity, VacuumEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import RideTheApiCoordinator
from .entity import RideTheApiEntity
from .mapping import activity_for, battery_level, vacuum_status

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
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiVacuum(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("vacuum")
    ]
    async_add_entities(entities)


class RideTheApiVacuum(RideTheApiEntity, StateVacuumEntity):
    """Un dispositivo che il catalogo dichiara capace di pulire."""

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        features = FEATURES
        if "set_fan_speed" in self.command_map:
            features |= VacuumEntityFeature.FAN_SPEED
        self._attr_supported_features = features

    @property
    def activity(self) -> Any:
        device = self._device
        if device is None:
            return None
        name = activity_for(vacuum_status(device.state))
        if name is None:
            return None
        return getattr(_VacuumActivity(), name, None)

    @property
    def battery_level(self) -> int | None:
        device = self._device
        return battery_level(device.state) if device is not None else None

    @property
    def fan_speed_list(self) -> list[str]:
        if "set_fan_speed" not in self.command_map:
            return []
        device = self._device
        speeds = device.state_value("fan_speed_list") if device is not None else None
        if isinstance(speeds, list):
            return [str(speed) for speed in speeds]
        return ["low", "medium", "high"]

    @property
    def fan_speed(self) -> str | None:
        device = self._device
        if device is None:
            return None
        speed = device.state_value("fan_speed")
        return str(speed) if speed is not None else None

    async def async_start(self) -> None:
        await self.async_send("start")

    async def async_stop(self, **kwargs: Any) -> None:
        await self.async_send("stop")

    async def async_pause(self) -> None:
        await self.async_send("pause")

    async def async_return_to_base(self, **kwargs: Any) -> None:
        await self.async_send("return_to_base")

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        await self.async_send("set_fan_speed", {"fan_speed": fan_speed})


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
