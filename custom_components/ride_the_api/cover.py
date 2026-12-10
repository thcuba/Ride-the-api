"""Cover platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverEntity,
    CoverEntityFeature,
)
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
    """Set up cover entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiCover(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("cover")
    ]
    async_add_entities(entities)


class RideTheApiCover(RideTheApiEntity, CoverEntity):
    """A cover backed by a hub device."""

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
        if "set_position" in self.command_map:
            features |= CoverEntityFeature.SET_POSITION
        self._attr_supported_features = features

    @property
    def current_cover_position(self) -> int | None:
        device = self._device
        if device is None:
            return None
        value = device.state_value("position")
        return None if value is None else int(value)

    @property
    def is_closed(self) -> bool | None:
        position = self.current_cover_position
        return None if position is None else position == 0

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.async_send("turn_on")

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.async_send("turn_off")

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        position = kwargs.get(ATTR_POSITION)
        if position is None:
            return
        await self.async_send("set_position", {"position": position})
