"""Button platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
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
    """Set up button entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiButton(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("button")
    ]
    async_add_entities(entities)


class RideTheApiButton(RideTheApiEntity, ButtonEntity):
    """A one-shot action backed by a hub device."""

    async def async_press(self) -> None:
        await self.async_send("press")
