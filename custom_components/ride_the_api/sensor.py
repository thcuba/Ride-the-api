"""Sensors: only what the catalog actually reports.

The hub already decided which readings a device deserves a sensor for, and with which device
class and unit. This platform just renders them, so a new capability needs no change here.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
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
    """Set up sensor entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiSensor(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("sensor")
    ]
    async_add_entities(entities)


class RideTheApiSensor(RideTheApiEntity, SensorEntity):
    """A reading reported by a hub device."""

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        self._attr_device_class = descriptor.get("device_class") or None
        self._attr_native_unit_of_measurement = descriptor.get("unit") or None

    @property
    def native_value(self) -> Any:
        device = self._device
        if device is None:
            return None
        attributes = self._descriptor.get("state_attributes") or {}
        key = attributes.get("value")
        if not isinstance(key, str):
            return None
        return device.state_value(key)
