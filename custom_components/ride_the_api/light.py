"""Light platform for the Ride-the-API integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ColorMode,
    LightEntity,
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
    """Set up light entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiLight(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("light")
    ]
    async_add_entities(entities)


class RideTheApiLight(RideTheApiEntity, LightEntity):
    """A light backed by a hub device."""

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        self._attr_color_mode = ColorMode.BRIGHTNESS
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}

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
    def brightness(self) -> int | None:
        device = self._device
        if device is None:
            return None
        value = device.state_value("brightness")
        return None if value is None else int(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_send("turn_on")
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        if brightness is not None:
            await self.async_send("set_brightness", {"brightness": brightness})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send("turn_off")
