"""Shared entity plumbing."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import RideApiCoordinator, RideDevice


class RideEntity(CoordinatorEntity[RideApiCoordinator]):
    """An entity whose device is one row of the catalog."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: RideApiCoordinator, device: RideDevice) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        self._attr_unique_id = f"{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.device_id)},
            name=device.name,
            manufacturer="ride-the-api",
            model=device.protocol or None,
            configuration_url=coordinator.client.base_url,
        )

    @property
    def _device(self) -> RideDevice | None:
        return self.coordinator.data.get(self._device_id)

    @property
    def available(self) -> bool:
        device = self._device
        return super().available and device is not None and device.available
