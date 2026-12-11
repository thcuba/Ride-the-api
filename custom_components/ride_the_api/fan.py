"""Fan platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import RideTheApiCoordinator
from .entity import RideTheApiEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up fan entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiFan(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("fan")
    ]
    async_add_entities(entities)


class RideTheApiFan(RideTheApiEntity, FanEntity):
    """A fan backed by a hub device."""

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        features = FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
        if "set_speed" in self.command_map:
            features |= FanEntityFeature.SET_SPEED
        self._attr_supported_features = features

    @property
    def is_on(self) -> bool | None:
        device = self._device
        if device is None:
            return None
        value = device.state_value("power")
        if value is None:
            value = device.state_value("on_off")
        return None if value is None else bool(value)

    @property
    def percentage(self) -> int | None:
        device = self._device
        if device is None:
            return None
        value = device.state_value("speed")
        return None if value is None else int(value)

    async def async_turn_on(self, percentage: int | None = None, **kwargs: Any) -> None:
        await self.async_send("turn_on")
        if percentage is not None:
            await self.async_send("set_speed", {"speed": percentage})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send("turn_off")

    async def async_set_percentage(self, percentage: int) -> None:
        await self.async_send("set_speed", {"speed": percentage})
