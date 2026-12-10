"""Binary sensor platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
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
    """Set up binary sensor entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiBinarySensor(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("binary_sensor")
    ]
    async_add_entities(entities)


class RideTheApiBinarySensor(RideTheApiEntity, BinarySensorEntity):
    """A boolean state reported by a hub device."""

    @property
    def is_on(self) -> bool | None:
        device = self._device
        if device is None:
            return None
        attributes = self._descriptor.get("state_attributes") or {}
        key = attributes.get("value")
        if not isinstance(key, str):
            return None
        value: Any = device.state_value(key)
        return None if value is None else bool(value)
