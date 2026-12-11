"""Switch platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    """Set up switch entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiSwitch(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("switch")
    ]
    async_add_entities(entities)


class RideTheApiSwitch(RideTheApiEntity, SwitchEntity):
    """An on/off control backed by a hub device."""

    @property
    def is_on(self) -> bool | None:
        device = self._device
        if device is None:
            return None
        attributes = self._descriptor.get("state_attributes") or {}
        key = attributes.get("value")
        value = device.state_value(key) if isinstance(key, str) else None
        if value is None:
            value = device.state_value("power")
        if value is None:
            value = device.state_value("on_off")
        return None if value is None else bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_send("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send("turn_off")
