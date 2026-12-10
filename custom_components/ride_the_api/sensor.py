"""Sensors: only what the catalog actually reports."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CAP_BATTERY, DOMAIN
from .coordinator import RideApiCoordinator, RideDevice
from .entity import RideEntity
from .mapping import battery_level


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: RideApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    def _add_new() -> None:
        new = [
            RideBatterySensor(coordinator, device)
            for device_id, device in coordinator.data.items()
            if CAP_BATTERY in device.capabilities and device_id not in known
        ]
        if new:
            known.update(entity._device_id for entity in new)  # noqa: SLF001
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class RideBatterySensor(RideEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "battery"

    def __init__(self, coordinator: RideApiCoordinator, device: RideDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_battery"

    @property
    def native_value(self) -> int | None:
        device = self._device
        return battery_level(device.state) if device is not None else None
